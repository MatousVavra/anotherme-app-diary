"""Diary MCP surface: no private data leaves through a tool, in either direction."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, TypeVar

import httpx
import pytest
from anotherme_app_sdk import AppDatabase
from diary_app.main import build_app
from fastapi import FastAPI
from httpx import AsyncClient
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from conftest import PROXY_HEADERS, make_config, wav_bytes

pytestmark = pytest.mark.anyio

T = TypeVar("T")

READ_TOOLS = {"diary_search", "diary_get_entry"}
WRITE_TOOLS = {
    "diary_create_manual_entry",
    "diary_update_transcript",
    "diary_set_private",
    "diary_propose_extraction",
}


@asynccontextmanager
async def running_app(
    tmp_path: Path,
) -> AsyncIterator[tuple[FastAPI, AsyncClient, AppDatabase]]:
    database = AppDatabase(tmp_path / "diary.db")
    app = build_app(
        config=make_config(tmp_path),
        db=database,
        static_dir=None,
        worker_enabled=False,
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://diary",
            headers=PROXY_HEADERS,
        ) as client:
            yield app, client, database
    await database.close()


async def with_session(
    app: FastAPI, action: Callable[[ClientSession], Awaitable[T]]
) -> T:
    def factory(**kwargs: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", **kwargs
        )

    async with streamablehttp_client(
        "http://test/mcp/",
        headers={"Authorization": "Bearer proxy-token-not-secret"},
        httpx_client_factory=factory,
    ) as (read, write, _session_id):
        async with ClientSession(read, write) as session:
            await session.initialize()
            return await action(session)


async def call(
    app: FastAPI, name: str, arguments: dict[str, Any]
) -> dict[str, Any] | list:
    result = await with_session(app, lambda session: session.call_tool(name, arguments))
    assert result.isError is False, result
    return json.loads(result.content[0].text)


async def call_raw(app: FastAPI, name: str, arguments: dict[str, Any]) -> Any:
    return await with_session(app, lambda session: session.call_tool(name, arguments))


async def create_manual(client: AsyncClient, text: str = "I met Ada", **extra: str) -> dict:
    response = await client.post(
        "/api/v1/entries", data={"title": "Manual", "transcript": text, **extra}
    )
    assert response.status_code == 201, response.text
    return response.json()


async def test_tools_expose_names_and_approval_metadata(tmp_path: Path) -> None:
    async with running_app(tmp_path) as (app, _client, _db):
        listed = await with_session(app, lambda session: session.list_tools())

    tools = {item.name: item for item in listed.tools}
    assert set(tools) == READ_TOOLS | WRITE_TOOLS
    for name in READ_TOOLS:
        assert tools[name].annotations.readOnlyHint is True
    for name in WRITE_TOOLS:
        assert tools[name].annotations.readOnlyHint is False
    # There is deliberately no include_private switch on any tool.
    schema = json.dumps({name: tools[name].inputSchema for name in tools})
    assert "include_private" not in schema


async def test_search_never_returns_private_entries(tmp_path: Path) -> None:
    async with running_app(tmp_path) as (app, client, _db):
        public = await create_manual(client, "apple public")
        private_response = await client.post(
            "/api/v1/entries",
            data={"title": "Private", "transcript": "apple secret", "private": "true"},
        )
        private = private_response.json()

        found = await call(app, "diary_search", {"q": "apple"})
        assert [item["id"] for item in found["items"]] == [public["id"]]

        refused = await call_raw(app, "diary_get_entry", {"entry_id": private["id"]})
        assert refused.isError is True
        assert "secret" not in json.dumps([item.text for item in refused.content])


async def test_no_tool_returns_audio_paths(tmp_path: Path) -> None:
    async with running_app(tmp_path) as (app, client, _db):
        response = await client.post(
            "/api/v1/entries",
            data={"title": "Voice"},
            files={"audio": ("note.wav", wav_bytes(), "audio/wav")},
        )
        entry = response.json()
        got = await call(app, "diary_get_entry", {"entry_id": entry["id"]})
        assert "audio_path" not in got
        searched = await call(app, "diary_search", {"q": "Voice"})
        assert "audio_path" not in json.dumps(searched)


async def test_create_and_update_transcript_tools(tmp_path: Path) -> None:
    async with running_app(tmp_path) as (app, _client, _db):
        created = await call(
            app,
            "diary_create_manual_entry",
            {"title": "Note", "transcript": "first words"},
        )
        updated = await call(
            app,
            "diary_update_transcript",
            {"entry_id": created["id"], "text": "second words"},
        )
        assert updated["transcript"] == "second words"
        assert updated["transcript_revision"] == 2


async def test_update_transcript_refuses_private_entries(tmp_path: Path) -> None:
    async with running_app(tmp_path) as (app, client, _db):
        entry = await create_manual(client, private="true")
        refused = await call_raw(
            app,
            "diary_update_transcript",
            {"entry_id": entry["id"], "text": "overwrite"},
        )
        assert refused.isError is True
        stored = (await client.get(f"/api/v1/entries/{entry['id']}")).json()
        assert stored["transcript"] == "I met Ada"


async def test_set_private_tool_can_only_make_private(tmp_path: Path) -> None:
    async with running_app(tmp_path) as (app, client, _db):
        entry = await create_manual(client)
        made_private = await call(
            app, "diary_set_private", {"entry_id": entry["id"], "private": True}
        )
        assert made_private["entry"]["is_private"] is True

        refused = await call_raw(
            app, "diary_set_private", {"entry_id": entry["id"], "private": False}
        )
        assert refused.isError is True
        stored = (await client.get(f"/api/v1/entries/{entry['id']}")).json()
        assert stored["is_private"] is True


async def test_set_private_twice_hides_private_entry(tmp_path: Path) -> None:
    async with running_app(tmp_path) as (app, client, _db):
        entry = await create_manual(client, "repeated privacy transcript")
        made_private = await call(
            app, "diary_set_private", {"entry_id": entry["id"], "private": True}
        )
        assert made_private["entry"]["is_private"] is True

        repeated = await call_raw(
            app, "diary_set_private", {"entry_id": entry["id"], "private": True}
        )
        content = json.dumps([item.text for item in repeated.content])
        assert repeated.isError is True, content
        assert "Entry not found" in content
        assert entry["transcript"] not in content
        assert "transcript" not in content
        assert "is_private" not in content


async def test_propose_extraction_refuses_private_entries(tmp_path: Path) -> None:
    async with running_app(tmp_path) as (app, client, _db):
        entry = await create_manual(client, private="true")
        refused = await call_raw(
            app, "diary_propose_extraction", {"entry_id": entry["id"]}
        )
        assert refused.isError is True


async def test_static_ui_shell_has_extraction_handoff_and_audio(tmp_path: Path) -> None:
    static = Path(__file__).resolve().parents[1] / "static"
    database = AppDatabase(tmp_path / "diary.db")
    app = build_app(
        config=make_config(tmp_path),
        db=database,
        static_dir=static,
        worker_enabled=False,
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://diary",
            headers=PROXY_HEADERS,
        ) as client:
            page = await client.get("/")
            script = await client.get("/app.js")
            dates = await client.get("/dates.js")
            ui_config = await client.get("/api/v1/ui/config")
    await database.close()

    assert page.status_code == 200
    for marker in (
        'id="record-button"',
        'id="compose-form"',
        'id="note-text"',
        'id="date-previous"',
        'id="date-next"',
        'id="entry-date-label"',
        'id="tab-summary"',
        'id="extraction-list"',
        'id="extract-entry"',
        'id="handoff-accepted"',
        'id="entry-audio"',
    ):
        assert marker in page.text, marker
    assert script.status_code == 200 and "textContent" in script.text
    assert dates.status_code == 200 and "shiftBacklogDate" in dates.text
    assert ui_config.json()["views"] == ["entries", "private"]
