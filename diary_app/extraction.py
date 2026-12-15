"""Core-backed extraction with a fixed, versioned prompt and strict parsing.

The model's answer is never trusted: every item must name a passage that appears
verbatim in the transcript, so the stored offsets are computed locally. Unverifiable
items are dropped instead of being stored as facts. Failures leave the transcript
untouched and mark extraction retryable.
"""

from __future__ import annotations

import json
from typing import Any, Protocol

from anotherme_app_sdk import CoreError
from pydantic import BaseModel, Field

from .models import ExtractionKind

EXTRACTION_PROMPT_VERSION = 1
MAX_EXTRACTED_ITEMS = 100
KINDS = ("commitment", "date", "person", "follow_up", "fact")

EXTRACTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["items"],
    "properties": {
        "items": {
            "type": "array",
            "maxItems": MAX_EXTRACTED_ITEMS,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["kind", "text", "source_passage", "confidence"],
                "properties": {
                    "kind": {"type": "string", "enum": list(KINDS)},
                    "text": {"type": "string"},
                    "source_passage": {"type": "string"},
                    "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                    "normalized": {"type": "object"},
                },
            },
        }
    },
}

SYSTEM_PROMPT = (
    f"You extract diary items (prompt version {EXTRACTION_PROMPT_VERSION}). "
    "Return only JSON matching the requested schema. Every source_passage must be an "
    "exact, verbatim substring of the user's transcript - never paraphrase it. "
    "kind is one of commitment, date, person, follow_up, fact. confidence is 0..1. "
    "Do not invent items that are not in the transcript."
)


class ExtractionError(Exception):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code


class ParsedItem(BaseModel):
    kind: ExtractionKind
    text: str
    source_passage: str
    passage_start: int = Field(ge=0)
    passage_end: int = Field(ge=0)
    confidence: float = Field(ge=0, le=1)
    normalized: dict[str, Any] = Field(default_factory=dict)


class Completions(Protocol):
    async def chat_completions(self, body: dict[str, Any]) -> dict[str, Any]: ...


def parse_extraction(content: str, transcript: str) -> list[ParsedItem]:
    try:
        document = json.loads(content)
    except ValueError:
        raise ExtractionError("INVALID_EXTRACTION", "The model answer was not JSON") from None
    if not isinstance(document, dict) or not isinstance(document.get("items"), list):
        raise ExtractionError("INVALID_EXTRACTION", "The model answer had no items")
    items: list[ParsedItem] = []
    for raw in document["items"][:MAX_EXTRACTED_ITEMS]:
        if not isinstance(raw, dict):
            raise ExtractionError("INVALID_EXTRACTION", "An item was not an object")
        kind = raw.get("kind")
        text = raw.get("text")
        passage = raw.get("source_passage")
        confidence = raw.get("confidence")
        if kind not in KINDS:
            raise ExtractionError("INVALID_EXTRACTION", "An item had an unknown kind")
        if not isinstance(text, str) or not text.strip():
            raise ExtractionError("INVALID_EXTRACTION", "An item had no text")
        if not isinstance(passage, str) or not passage:
            raise ExtractionError("INVALID_EXTRACTION", "An item had no source passage")
        if (
            isinstance(confidence, bool)
            or not isinstance(confidence, (int, float))
            or not 0 <= confidence <= 1
        ):
            raise ExtractionError("INVALID_EXTRACTION", "An item had an invalid confidence")
        start = transcript.find(passage)
        if start < 0:
            # Cannot verify the claim against the source: never store a fabricated offset.
            continue
        normalized = raw.get("normalized")
        items.append(
            ParsedItem(
                kind=kind,
                text=text.strip(),
                source_passage=passage,
                passage_start=start,
                passage_end=start + len(passage),
                confidence=float(confidence),
                normalized=normalized if isinstance(normalized, dict) else {},
            )
        )
    return items


class CoreExtractionProvider:
    """Calls Core's internal OpenAI-compatible gateway with the app's scoped token."""

    def __init__(self, completions: Completions, *, model: str) -> None:
        self.completions = completions
        self.model = model

    async def extract(self, transcript: str) -> list[ParsedItem]:
        body = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": transcript},
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "diary_extraction",
                    "strict": True,
                    "schema": EXTRACTION_SCHEMA,
                },
            },
            "temperature": 0,
        }
        try:
            response = await self.completions.chat_completions(body)
        except CoreError:
            raise ExtractionError(
                "CORE_UNAVAILABLE", "Extraction could not reach Core"
            ) from None
        try:
            content = response["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise ExtractionError(
                "INVALID_RESPONSE", "Core returned no usable completion"
            ) from None
        if not isinstance(content, str):
            raise ExtractionError("INVALID_RESPONSE", "Core returned no usable completion")
        return parse_extraction(content, transcript)
