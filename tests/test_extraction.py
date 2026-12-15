from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from anotherme_app_sdk import AppDatabase
from diary_app.extraction import (
    EXTRACTION_SCHEMA,
    CoreExtractionProvider,
    ExtractionError,
    parse_extraction,
)
from diary_app.main import build_app
from httpx import AsyncClient

from conftest import PROXY_HEADERS, make_config

pytestmark = pytest.mark.anyio

TRANSCRIPT = "I promised to call Ada about the dentist on Friday. The car needs an oil change."

VALID_ANSWER = {
    "items": [
        {
            "kind": "commitment",
            "text": "Call Ada about the dentist",
            "source_passage": "call Ada about the dentist",
            "confidence": 0.9,
            "normalized": {"person": "Ada"},
        },
        {
            "kind": "follow_up",
            "text": "Oil change",
            "source_passage": "oil change",
            "confidence": 0.6,
        },
    ]
}


class FakeCoreCompletions:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.during_call: Callable[[], Awaitable[None]] | None = None
        self.answer: dict[str, Any] = {
            "choices": [
                {"message": {"content": json.dumps(VALID_ANSWER)}}
            ]
        }

    async def chat_completions(self, body: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(body)
        if self.during_call is not None:
            await self.during_call()
        return self.answer


@asynccontextmanager
async def running_app(
    tmp_path: Path, *, core: FakeCoreCompletions | None = None
) -> AsyncIterator[AsyncClient]:
    database = AppDatabase(tmp_path / "diary.db")
    provider = (
        CoreExtractionProvider(core, model="test-model") if core is not None else None
    )
    app = build_app(
        config=make_config(tmp_path),
        db=database,
        static_dir=None,
        worker_enabled=False,
        extraction_provider=provider,
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://diary",
            headers=PROXY_HEADERS,
        ) as client:
            yield client
    await database.close()


async def create_manual(client: AsyncClient, text: str = TRANSCRIPT, **extra: str) -> dict:
    response = await client.post(
        "/api/v1/entries", data={"title": "Today", "transcript": text, **extra}
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_parser_validates_verbatim_passages_and_offsets() -> None:
    items = parse_extraction(json.dumps(VALID_ANSWER), TRANSCRIPT)

    assert [item.kind for item in items] == ["commitment", "follow_up"]
    first = items[0]
    assert first.source_passage == "call Ada about the dentist"
    assert TRANSCRIPT[first.passage_start : first.passage_end] == first.source_passage
    assert first.normalized == {"person": "Ada"}


def test_parser_drops_unverifiable_passages_instead_of_fabricating() -> None:
    answer = {
        "items": [
            {
                "kind": "fact",
                "text": "Invented",
                "source_passage": "this never appears",
                "confidence": 0.5,
            }
        ]
    }
    assert parse_extraction(json.dumps(answer), TRANSCRIPT) == []


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        json.dumps({"items": "nope"}),
        json.dumps({"items": [{"kind": "unknown", "text": "x", "source_passage": "x", "confidence": 0.5}]}),
        json.dumps({"items": [{"kind": "fact", "text": "", "source_passage": "x", "confidence": 0.5}]}),
        json.dumps({"items": [{"kind": "fact", "text": "x", "source_passage": "x", "confidence": 5}]}),
    ],
)
def test_parser_rejects_invalid_output(content: str) -> None:
    with pytest.raises(ExtractionError):
        parse_extraction(content, TRANSCRIPT)


def test_parser_caps_items_at_one_hundred() -> None:
    answer = {
        "items": [
            {
                "kind": "fact",
                "text": "fact",
                "source_passage": "The car",
                "confidence": 0.5,
            }
            for _ in range(150)
        ]
    }
    assert len(parse_extraction(json.dumps(answer), TRANSCRIPT)) == 100


async def test_extract_endpoint_stores_source_linked_items(tmp_path: Path) -> None:
    core = FakeCoreCompletions()
    async with running_app(tmp_path, core=core) as client:
        entry = await create_manual(client)
        response = await client.post(f"/api/v1/entries/{entry['id']}/extract")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["extraction_state"] == "proposed"
        assert len(body["items"]) == 2
        first = body["items"][0]
        assert first["state"] == "proposed"
        assert TRANSCRIPT[first["passage_start"] : first["passage_end"]] == first["source_passage"]

        stored = (await client.get(f"/api/v1/entries/{entry['id']}")).json()
        assert stored["extraction_state"] == "proposed"
        assert stored["extraction_model"] == "test-model"

    body = core.calls[0]
    assert body["model"] == "test-model"
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["schema"] == EXTRACTION_SCHEMA
    sent = json.dumps(body)
    assert "audio_path" not in sent


async def test_extraction_is_not_repeated_for_the_same_revision(tmp_path: Path) -> None:
    core = FakeCoreCompletions()
    async with running_app(tmp_path, core=core) as client:
        entry = await create_manual(client)
        await client.post(f"/api/v1/entries/{entry['id']}/extract")
        second = await client.post(f"/api/v1/entries/{entry['id']}/extract")
        assert second.status_code == 200
        assert second.json()["cached"] is True
    assert len(core.calls) == 1


async def test_private_entry_is_never_extracted(tmp_path: Path) -> None:
    core = FakeCoreCompletions()
    async with running_app(tmp_path, core=core) as client:
        entry = await create_manual(client, private="true")
        refused = await client.post(f"/api/v1/entries/{entry['id']}/extract")
        assert refused.status_code == 409
        assert core.calls == []


async def test_failed_extraction_leaves_the_transcript_and_is_retryable(
    tmp_path: Path,
) -> None:
    core = FakeCoreCompletions()
    core.answer = {"choices": [{"message": {"content": "garbage"}}]}
    async with running_app(tmp_path, core=core) as client:
        entry = await create_manual(client)
        failed = await client.post(f"/api/v1/entries/{entry['id']}/extract")
        assert failed.status_code == 502
        stored = (await client.get(f"/api/v1/entries/{entry['id']}")).json()
        assert stored["transcript"] == TRANSCRIPT
        assert stored["extraction_state"] == "failed"
        assert stored["extraction_error"] == "INVALID_EXTRACTION"

        core.answer = {"choices": [{"message": {"content": json.dumps(VALID_ANSWER)}}]}
        retried = await client.post(f"/api/v1/entries/{entry['id']}/extract")
        assert retried.status_code == 200
        assert len(retried.json()["items"]) == 2


async def test_extraction_without_a_configured_model_is_refused(tmp_path: Path) -> None:
    async with running_app(tmp_path) as client:
        entry = await create_manual(client)
        refused = await client.post(f"/api/v1/entries/{entry['id']}/extract")
        assert refused.status_code == 409


async def test_extraction_stamps_the_external_disclosure(tmp_path: Path) -> None:
    core = FakeCoreCompletions()
    async with running_app(tmp_path, core=core) as client:
        entry = await create_manual(client)
        await client.post(f"/api/v1/entries/{entry['id']}/extract")
        processed = (await client.get(f"/api/v1/entries/{entry['id']}")).json()
        assert processed["last_external_disclosure_at"] is not None

        marked = await client.post(
            f"/api/v1/entries/{entry['id']}/privacy", json={"private": True}
        )
        assert marked.json()["warning"] is not None


async def test_re_extraction_retires_stale_proposed_items(tmp_path: Path) -> None:
    core = FakeCoreCompletions()
    async with running_app(tmp_path, core=core) as client:
        entry = await create_manual(client)
        first = (await client.post(f"/api/v1/entries/{entry['id']}/extract")).json()
        assert len(first["items"]) == 2
        await client.post(
            f"/api/v1/entries/{entry['id']}/transcript",
            json={"text": TRANSCRIPT + " One more fact."},
        )
        second = (await client.post(f"/api/v1/entries/{entry['id']}/extract")).json()
        assert len(second["items"]) >= 2

        listed = (
            await client.get("/api/v1/extractions", params={"entry_id": entry["id"]})
        ).json()["items"]
        states = {item["id"]: item["state"] for item in listed}
        old_ids = {item["id"] for item in first["items"]}
        assert all(states[item] == "rejected" for item in old_ids)
        assert sum(1 for state in states.values() if state == "proposed") == 2


async def test_a_transcript_edit_during_extraction_is_not_cached(tmp_path: Path) -> None:
    """Proposals from the old text must never be stamped with the new revision."""
    core = FakeCoreCompletions()
    async with running_app(tmp_path, core=core) as client:
        entry = await create_manual(client)

        async def edit_while_the_model_runs() -> None:
            response = await client.post(
                f"/api/v1/entries/{entry['id']}/transcript",
                json={"text": "A different transcript, written mid-call"},
            )
            assert response.status_code == 200, response.text

        core.during_call = edit_while_the_model_runs
        raced = await client.post(f"/api/v1/entries/{entry['id']}/extract")
        assert raced.status_code == 409, raced.text
        stored = (await client.get(f"/api/v1/entries/{entry['id']}")).json()
        assert stored["extraction_state"] != "proposed"
