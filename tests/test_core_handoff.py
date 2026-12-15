"""The restricted Core chat handoff: explicit source, explicit items, allowed tools only."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import httpx2
import pytest
from anotherme_app_sdk import AppDatabase
from diary_app.core_client import DiaryCore
from diary_app.extraction import CoreExtractionProvider
from diary_app.main import build_app
from httpx import AsyncClient

from conftest import PROXY_HEADERS, make_config

pytestmark = pytest.mark.anyio

RUN_ID = "0f0f6b9c-1a2b-4c3d-8e9f-000000000001"
ALLOWED_TOOLS = [
    {"app_id": "io.anotherme.calendar", "tool_name": "calendar_create_event"}
]
TRANSCRIPT = "I promised to call Ada about the dentist on Friday."


class FakeCompletions:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def chat_completions(self, body: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(body)
        answer = {
            "items": [
                {
                    "kind": "commitment",
                    "text": "Call Ada about the dentist",
                    "source_passage": "call Ada about the dentist",
                    "confidence": 0.9,
                },
                {
                    "kind": "follow_up",
                    "text": "Friday",
                    "source_passage": "on Friday",
                    "confidence": 0.5,
                },
            ]
        }
        return {"choices": [{"message": {"content": json.dumps(answer)}}]}


class FakeCore:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict[str, Any]]] = []
        self.run = {
            "run_id": RUN_ID,
            "status": "awaiting_approval",
            "content": "",
            "error_code": None,
            "usage": {
                "input_tokens": 10,
                "output_tokens": 0,
                "input_cost_micros": 1,
                "output_cost_micros": 0,
                "usage_source": "measured",
            },
            "created_at": "2026-01-01T00:00:00+00:00",
            "completed_at": None,
        }

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content or b"{}")
        self.requests.append((request.method, request.url.path, body))
        if request.method == "POST":
            return httpx2.Response(200, json=self.run)
        return httpx2.Response(
            200, json={**self.run, "status": "completed", "content": "Event created."}
        )

    def diary_core(self, config) -> DiaryCore:
        return DiaryCore(
            config,
            client_factory=lambda **kwargs: httpx2.AsyncClient(
                transport=httpx2.MockTransport(self.handler), **kwargs
            ),
        )


@asynccontextmanager
async def running_app(
    tmp_path: Path,
) -> AsyncIterator[tuple[AsyncClient, FakeCore, FakeCompletions]]:
    fake_core = FakeCore()
    completions = FakeCompletions()
    database = AppDatabase(tmp_path / "diary.db")
    config = make_config(tmp_path)
    app = build_app(
        config=config,
        db=database,
        static_dir=None,
        worker_enabled=False,
        extraction_provider=CoreExtractionProvider(completions, model="test-model"),
        core=fake_core.diary_core(config),
        handoff_allowed_tools=ALLOWED_TOOLS,
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://diary",
            headers=PROXY_HEADERS,
        ) as client:
            yield client, fake_core, completions
    await database.close()


async def prepared_entry(client: AsyncClient) -> tuple[dict, list[dict]]:
    entry = (
        await client.post(
            "/api/v1/entries", data={"title": "Today", "transcript": TRANSCRIPT}
        )
    ).json()
    extracted = (await client.post(f"/api/v1/entries/{entry['id']}/extract")).json()
    return entry, extracted["items"]


async def test_handoff_sends_only_accepted_items_with_source_and_tools(
    tmp_path: Path,
) -> None:
    async with running_app(tmp_path) as (client, fake_core, _completions):
        entry, items = await prepared_entry(client)
        accepted = next(item for item in items if item["kind"] == "commitment")
        rejected = next(item for item in items if item["kind"] == "follow_up")
        await client.post(f"/api/v1/extractions/{accepted['id']}/accept")
        await client.post(f"/api/v1/extractions/{rejected['id']}/reject")

        response = await client.post(
            f"/api/v1/entries/{entry['id']}/handoff",
            json={"item_ids": [accepted["id"]]},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["run_id"] == RUN_ID
        assert body["status"] == "awaiting_approval"

        status = await client.get(f"/api/v1/runs/{RUN_ID}")
        assert status.status_code == 200
        assert status.json()["status"] == "completed"

    method, path, sent = fake_core.requests[0]
    assert (method, path) == ("POST", "/internal/v1/chat/runs")
    assert sent["allowed_tools"] == ALLOWED_TOOLS
    assert str(entry["id"]) in sent["source"]
    assert "Call Ada about the dentist" in sent["prompt"]
    assert "Friday" not in sent["prompt"]
    assert len(sent["idempotency_key"]) >= 8


async def test_a_chat_run_waits_longer_than_an_ordinary_read(tmp_path: Path) -> None:
    """Core drives the whole run before answering; 30 s would abandon most real answers."""
    captured: list[dict[str, Any]] = []

    def factory(**kwargs: Any) -> httpx2.AsyncClient:
        captured.append(kwargs)
        return httpx2.AsyncClient(
            transport=httpx2.MockTransport(
                lambda request: httpx2.Response(200, json={"run_id": RUN_ID})
            ),
            **kwargs,
        )

    core = DiaryCore(make_config(tmp_path), client_factory=factory)
    await core.run_chat(prompt="p", idempotency_key="a" * 8, source="s", allowed_tools=[])

    assert captured[0]["timeout"].read >= 600.0


async def test_an_edited_item_changes_the_handoff_identity(tmp_path: Path) -> None:
    async with running_app(tmp_path) as (client, fake_core, _completions):
        entry, items = await prepared_entry(client)
        item = next(item for item in items if item["kind"] == "commitment")
        await client.post(f"/api/v1/extractions/{item['id']}/accept")
        first = await client.post(
            f"/api/v1/entries/{entry['id']}/handoff", json={"item_ids": [item["id"]]}
        )
        assert first.status_code == 200, first.text

        edited = await client.post(
            f"/api/v1/extractions/{item['id']}/edit", json={"text": "Call Ada tomorrow"}
        )
        assert edited.status_code == 200, edited.text
        await client.post(f"/api/v1/extractions/{item['id']}/accept")
        second = await client.post(
            f"/api/v1/entries/{entry['id']}/handoff", json={"item_ids": [item["id"]]}
        )
        assert second.status_code == 200, second.text

    keys = [sent["idempotency_key"] for _method, _path, sent in fake_core.requests]
    # Same ids, different text: Core must not replay the first run for the edited prompt.
    assert len(keys) == 2
    assert keys[0] != keys[1]


async def test_handoff_requires_accepted_items(tmp_path: Path) -> None:
    async with running_app(tmp_path) as (client, fake_core, _completions):
        entry, items = await prepared_entry(client)
        refused = await client.post(
            f"/api/v1/entries/{entry['id']}/handoff",
            json={"item_ids": [items[0]["id"]]},
        )
        assert refused.status_code == 409
        assert fake_core.requests == []


async def test_private_entry_is_never_handed_off(tmp_path: Path) -> None:
    async with running_app(tmp_path) as (client, fake_core, _completions):
        entry, items = await prepared_entry(client)
        await client.post(f"/api/v1/extractions/{items[0]['id']}/accept")
        await client.post(
            f"/api/v1/entries/{entry['id']}/privacy", json={"private": True}
        )
        refused = await client.post(
            f"/api/v1/entries/{entry['id']}/handoff",
            json={"item_ids": [items[0]["id"]]},
        )
        assert refused.status_code == 409
        assert fake_core.requests == []


async def test_handoff_without_tools_sends_an_empty_toolset(tmp_path: Path) -> None:
    fake_core = FakeCore()
    completions = FakeCompletions()
    database = AppDatabase(tmp_path / "diary.db")
    config = make_config(tmp_path)
    app = build_app(
        config=config,
        db=database,
        static_dir=None,
        worker_enabled=False,
        extraction_provider=CoreExtractionProvider(completions, model="test-model"),
        core=fake_core.diary_core(config),
        handoff_allowed_tools=[],
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://diary",
            headers=PROXY_HEADERS,
        ) as client:
            entry, items = await prepared_entry(client)
            await client.post(f"/api/v1/extractions/{items[0]['id']}/accept")
            response = await client.post(
                f"/api/v1/entries/{entry['id']}/handoff",
                json={"item_ids": [items[0]["id"]]},
            )
            assert response.status_code == 200, response.text
    await database.close()
    assert fake_core.requests[0][2]["allowed_tools"] == []
