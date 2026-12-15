"""Diary domain types.

An entry's transcript history is append-only, extracted items keep provenance and
confidence, and ``is_private`` is a first-class field: privacy is a data property, not a
hidden UI row.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator

ProcessingState = Literal[
    "private",
    "uploaded",
    "queued",
    "transcribing",
    "ready",
    "failed",
    "needs_transcript",
]
RevisionActor = Literal["user", "transcription", "import"]
ExtractionKind = Literal["commitment", "date", "person", "follow_up", "fact"]
ExtractionState = Literal["proposed", "accepted", "edited", "rejected", "private"]


def iana_timezone(value: str) -> str:
    text = value.strip()
    try:
        ZoneInfo(text)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError("timezone must be an IANA timezone name") from None
    return text


class AudioSource(BaseModel):
    """What was uploaded, as evidence: original name kept, storage name derived."""

    model_config = ConfigDict(extra="forbid")

    original_filename: str = Field(max_length=255)
    mime: str = Field(max_length=100)
    bytes: int = Field(ge=0)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class DiaryEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    title: str = Field(min_length=1, max_length=300)
    recorded_at: datetime
    timezone: str = "UTC"
    duration_seconds: float | None = None
    language: str | None = Field(default=None, max_length=35)
    audio_path: str | None = None
    audio_retained: bool = True
    transcript: str = Field(default="", max_length=500_000)
    transcript_revision: int = Field(default=0, ge=0)
    processing_state: ProcessingState
    source: AudioSource | None = None
    transcription_model: str | None = Field(default=None, max_length=200)
    error_code: str | None = Field(default=None, max_length=100)
    extraction_state: str = Field(default="none", max_length=30)
    extraction_revision: int = Field(default=0, ge=0)
    extraction_model: str | None = Field(default=None, max_length=200)
    extraction_error: str | None = Field(default=None, max_length=100)
    is_private: bool = False
    last_external_disclosure_at: datetime | None = None
    created_at: datetime
    updated_at: datetime

    @field_validator("timezone")
    @classmethod
    def _iana(cls, value: str) -> str:
        return iana_timezone(value)

    @field_validator("recorded_at", "last_external_disclosure_at", "created_at", "updated_at")
    @classmethod
    def _aware(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("datetime must include a timezone offset")
        return value.astimezone(UTC)


class EntryPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = None
    recorded_at: datetime | None = None
    timezone: str | None = None
    audio_retained: bool | None = None


class TranscriptUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(max_length=500_000)
    model: str | None = Field(default=None, max_length=200)


class PrivacyUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    private: bool


class TranscriptRevision(BaseModel):
    id: UUID
    entry_id: UUID
    text: str
    actor: RevisionActor
    model: str | None = None
    created_at: datetime


class ExtractedItem(BaseModel):
    id: UUID
    entry_id: UUID
    kind: ExtractionKind
    text: str
    normalized: dict[str, Any] = Field(default_factory=dict)
    source_passage: str
    passage_start: int
    passage_end: int
    confidence: float = Field(ge=0, le=1)
    state: ExtractionState
    revision: int
    created_at: datetime
    updated_at: datetime


class ExtractionEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str | None = Field(default=None, max_length=10_000)
    normalized: dict[str, Any] | None = None


class HandoffRequest(BaseModel):
    """Explicit selection of accepted, non-private items to send to Core chat."""

    model_config = ConfigDict(extra="forbid")

    item_ids: list[UUID] = Field(min_length=1, max_length=100)
