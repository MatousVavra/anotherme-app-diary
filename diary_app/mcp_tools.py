"""Diary MCP tools.

Reads are ordinary-only: there is no include_private switch, a private entry is
indistinguishable from a missing one, and no tool returns audio paths or bytes.
Writes are approval-required, and MCP can only move an entry *into* the private area -
leaving it is an explicit UI action.
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from anotherme_app_sdk import create_mcp, dump_json, tool
from mcp.server.fastmcp import FastMCP

from .models import PrivacyUpdate, TranscriptUpdate
from .service import DiaryError, DiaryService


def _public(entry: object) -> dict:
    """The entry without the audio location: no tool returns private audio/paths."""
    data = entry.model_dump(mode="json")  # type: ignore[union-attr]
    data.pop("audio_path", None)
    return data


def create_diary_mcp(service: DiaryService) -> FastMCP:
    mcp = create_mcp(
        "AnotherMe Diary",
        instructions=(
            "Read and manage the user's diary. Private entries are invisible to every "
            "tool. Writes require the user's approval."
        ),
    )

    @tool(mcp, read_only=True)
    async def diary_search(q: str, limit: int = 20) -> str:
        """Search non-private diary entries by title or transcript."""
        body = await service.list_entries(
            q=q, private=False, limit=min(max(limit, 1), 200)
        )
        items = [
            {key: value for key, value in item.items() if key != "audio_path"}
            for item in body["items"]
        ]
        return dump_json({"items": items, "total": body["total"]})

    @tool(mcp, read_only=True)
    async def diary_get_entry(entry_id: str) -> str:
        """Read one non-private entry by id; private entries are not found."""
        return dump_json(_public(await service.get_public_entry(UUID(entry_id))))

    @tool(mcp)
    async def diary_create_manual_entry(
        title: str, transcript: str, recorded_at: datetime | None = None
    ) -> str:
        """Create a manual diary entry. Changes the user's data; requires approval."""
        entry = await service.create_entry(
            title=title,
            recorded_at=recorded_at,
            timezone="UTC",
            private=False,
            transcript=transcript,
            upload=None,
            audio_retained=True,
        )
        return dump_json(_public(entry))

    @tool(mcp)
    async def diary_update_transcript(entry_id: str, text: str) -> str:
        """Replace an entry's transcript (a new revision is kept). Requires approval."""
        entry = await service.get_public_entry(UUID(entry_id))
        updated = await service.update_transcript(entry.id, TranscriptUpdate(text=text))
        return dump_json(_public(updated))

    @tool(mcp)
    async def diary_set_private(entry_id: str, private: bool = True) -> str:
        """Move an entry into the private area. MCP can only make an entry private;
        leaving it is an explicit UI action. Requires approval."""
        if not private:
            raise DiaryError(
                403, "PRIVATE_ONLY", "MCP can only make an entry private"
            )
        entry = await service.get_public_entry(UUID(entry_id))
        result = await service.set_privacy(entry.id, PrivacyUpdate(private=True))
        return dump_json({"entry": _public(result["entry"]), "warning": result["warning"]})

    @tool(mcp)
    async def diary_propose_extraction(entry_id: str) -> str:
        """Propose source-linked items from a non-private transcript; nothing is
        accepted automatically. Requires approval."""
        return dump_json(await service.extract_entry(UUID(entry_id)))

    return mcp
