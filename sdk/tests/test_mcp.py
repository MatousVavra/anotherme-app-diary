"""MCP helper against a real FastMCP Streamable HTTP ASGI server, in process."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Any, TypeVar
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from pydantic import BaseModel

from anotherme_app_sdk import (
    Config,
    create_app,
    create_mcp,
    dump_json,
    mount_mcp,
    tool,
    validate_model,
)

T = TypeVar("T")

APP_ID = "com.example.notes"
PROXY_TOKEN = "proxy-token-value"


def make_config() -> Config:
    return Config(
        app_id=APP_ID,
        core_url="http://core:8000",
        app_token="app-token-value",
        proxy_token=PROXY_TOKEN,
        root_path=f"/apps/{APP_ID}/",
        data_dir=Path("/data"),
    )


def test_create_mcp_is_stateless_streamable_http() -> None:
    server = create_mcp("SDK test", instructions="be useful")

    assert server.settings.stateless_http is True
    assert server.instructions == "be useful"


@pytest.mark.parametrize("name", ["", "   ", "x" * 129])
def test_create_mcp_refuses_an_empty_or_unbounded_name(name: str) -> None:
    with pytest.raises(ValueError):
        create_mcp(name)


@pytest.mark.parametrize(
    "path",
    ["", "mcp", "/", "/mcp/", "//mcp", "/mcp//tools", "/mcp/{tool}", "/mcp/*", "/mcp?x=1", "/mcp#x", "/mcp\\x", "/mcp x"],
)
def test_mount_refuses_an_unsafe_path(path: str) -> None:
    app = FastAPI()
    server = create_mcp("SDK test")

    with pytest.raises(ValueError):
        mount_mcp(app, server, path)


def test_duplicate_tool_names_are_refused() -> None:
    server = create_mcp("SDK test")

    @tool(server, read_only=True)
    async def same(value: str) -> str:
        return value

    with pytest.raises(ValueError):

        @tool(server, read_only=True)
        async def same(value: str) -> str:  # noqa: F811 - deliberate duplicate registration
            return value


@asynccontextmanager
async def running_mcp_app() -> AsyncIterator[FastAPI]:
    server = create_mcp("SDK test")

    @tool(server, read_only=True)
    async def lookup(value: str) -> str:
        return f"found:{value}"

    @tool(server)
    async def write_note(value: str) -> str:
        return f"wrote:{value}"

    @tool(server, read_only=True)
    async def counted(value: int) -> int:
        return value + 1

    app = create_app("SDK test", config=make_config(), mcp_factory=lambda: server)
    async with app.router.lifespan_context(app):
        yield app


async def with_session(
    app: FastAPI,
    action: Callable[[ClientSession], Awaitable[T]],
    *,
    headers: dict[str, str] | None = None,
) -> T:
    def factory(**kwargs: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", **kwargs
        )

    async with streamablehttp_client(
        "http://test/mcp/",
        headers=(
            headers
            if headers is not None
            else {"Authorization": f"Bearer {PROXY_TOKEN}"}
        ),
        httpx_client_factory=factory,
    ) as (read, write, _session_id):
        async with ClientSession(read, write) as session:
            await session.initialize()
            return await action(session)


@pytest.mark.anyio
async def test_mcp_is_service_only() -> None:
    """No credential, or the browser's Core token, is refused before a session can be used."""
    async with running_mcp_app() as app:
        for headers in (
            {},
            {"x-anotherme-core-token": PROXY_TOKEN},
            {"Authorization": "Bearer wrong-token"},
        ):
            with pytest.raises(Exception):
                await with_session(app, lambda session: session.list_tools(), headers=headers)


@pytest.mark.anyio
async def test_real_fastmcp_server_lists_and_annotates_tools() -> None:
    async with running_mcp_app() as app:
        listed = await with_session(app, lambda session: session.list_tools())

    tools = {item.name: item for item in listed.tools}
    assert set(tools) == {"lookup", "write_note", "counted"}
    assert tools["lookup"].annotations is not None
    assert tools["lookup"].annotations.readOnlyHint is True
    assert tools["write_note"].annotations is not None
    assert tools["write_note"].annotations.readOnlyHint is False
    assert tools["counted"].inputSchema["properties"]["value"]["type"] == "integer"


@pytest.mark.anyio
async def test_real_fastmcp_server_calls_read_and_write_tools() -> None:
    async with running_mcp_app() as app:
        read = await with_session(
            app, lambda session: session.call_tool("lookup", {"value": "x"})
        )
        write = await with_session(
            app, lambda session: session.call_tool("write_note", {"value": "x"})
        )

    assert read.isError is False
    assert read.content[0].text == "found:x"
    assert write.isError is False
    assert write.content[0].text == "wrote:x"


@pytest.mark.anyio
async def test_real_fastmcp_server_validates_tool_input() -> None:
    async with running_mcp_app() as app:
        good = await with_session(
            app, lambda session: session.call_tool("counted", {"value": 2})
        )
        bad = await with_session(
            app, lambda session: session.call_tool("counted", {"value": "two"})
        )

    assert good.isError is False
    assert good.content[0].text == "3"
    assert bad.isError is True


def test_validate_model_refuses_bad_input_without_echoing_it() -> None:
    class Note(BaseModel):
        text: str

    assert validate_model(Note, {"text": "hi"}).text == "hi"
    with pytest.raises(ValueError) as caught:
        validate_model(Note, {"text": 1})
    assert "Note" in str(caught.value)
    assert "1" not in str(caught.value)


def test_dump_json_serializes_models_uuids_dates_and_plain_values() -> None:
    class Note(BaseModel):
        text: str

    assert dump_json(Note(text="hi")) == '{"text":"hi"}'
    assert json.loads(dump_json({"id": UUID(int=1), "when": date(2026, 12, 14)})) == {
        "id": "00000000-0000-0000-0000-000000000001",
        "when": "2026-12-14",
    }
    assert dump_json({"a": 1}) == '{"a": 1}'
