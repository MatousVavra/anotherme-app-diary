"""Privacy is tested at the real boundaries, not by hiding UI rows.

A private entry must make zero external transcription calls, must never appear in
ordinary lists or search, and must have its own explicit area. Marking an entry
private later cannot undo earlier disclosure, so it is reported instead.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient

from conftest import Diary, wav_bytes
from test_diary_api import _insert_item, create_audio, create_manual

pytestmark = pytest.mark.anyio


async def test_private_entry_before_processing_makes_no_transcriber_call(
    diary: Diary,
) -> None:
    entry = await create_audio(diary.client, private=True)
    assert entry["processing_state"] == "private"

    refused = await diary.client.post(f"/api/v1/entries/{entry['id']}/retranscribe")
    assert refused.status_code == 409
    assert diary.transcriber.calls == []

    await diary.worker.run_once()
    assert diary.transcriber.calls == []


async def test_ordinary_list_and_search_never_return_private_entries(
    diary: Diary,
) -> None:
    public = await create_manual(diary.client, "apple pie recipe", title="Public")
    private_response = await diary.client.post(
        "/api/v1/entries",
        data={"title": "Private", "transcript": "secret apple entry", "private": "true"},
    )
    assert private_response.status_code == 201
    private = private_response.json()

    listed = (await diary.client.get("/api/v1/entries")).json()
    assert [item["id"] for item in listed["items"]] == [public["id"]]

    searched = (await diary.client.get("/api/v1/entries", params={"q": "apple"})).json()
    assert [item["id"] for item in searched["items"]] == [public["id"]]

    explicit = (
        await diary.client.get("/api/v1/entries", params={"private": True})
    ).json()
    assert [item["id"] for item in explicit["items"]] == [private["id"]]


async def test_private_search_is_explicit_and_private_only(diary: Diary) -> None:
    await create_manual(diary.client, "apple pie recipe", title="Public")
    await diary.client.post(
        "/api/v1/entries",
        data={"title": "Private", "transcript": "secret apple entry", "private": "true"},
    )

    private = (await diary.client.get("/api/v1/private/search", params={"q": "apple"})).json()
    assert len(private["items"]) == 1
    assert private["items"][0]["title"] == "Private"
    assert "apple" in private["items"][0]["snippet"]

    nothing = (await diary.client.get("/api/v1/private/search", params={"q": "recipe"})).json()
    assert nothing["items"] == []


async def test_marking_private_after_processing_discloses_the_past(
    diary: Diary,
) -> None:
    entry = await create_audio(diary.client)
    await diary.client.post(f"/api/v1/entries/{entry['id']}/retranscribe")
    await diary.worker.run_once()
    assert len(diary.transcriber.calls) == 1

    response = await diary.client.post(
        f"/api/v1/entries/{entry['id']}/privacy", json={"private": True}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["entry"]["is_private"] is True
    assert body["entry"]["last_external_disclosure_at"] is not None
    assert body["warning"]

    listed = (await diary.client.get("/api/v1/entries")).json()
    assert listed["items"] == []
    searched = (await diary.client.get("/api/v1/entries", params={"q": "transcribed"})).json()
    assert searched["items"] == []
    explicit = (
        await diary.client.get("/api/v1/entries", params={"private": True})
    ).json()
    assert [item["id"] for item in explicit["items"]] == [entry["id"]]


async def test_marking_private_before_processing_cancels_the_queue(
    diary: Diary,
) -> None:
    entry = await create_audio(diary.client)
    await diary.client.post(f"/api/v1/entries/{entry['id']}/retranscribe")
    response = await diary.client.post(
        f"/api/v1/entries/{entry['id']}/privacy", json={"private": True}
    )
    assert response.status_code == 200
    assert response.json()["entry"]["last_external_disclosure_at"] is None
    assert response.json()["warning"] is None

    await diary.worker.run_once()
    assert diary.transcriber.calls == []
    jobs = await diary.db.fetch_all("SELECT state FROM transcription_jobs")
    assert [row["state"] for row in jobs] == ["cancelled"]


async def test_private_entry_audio_is_not_transcribed_after_unmarking_requires_explicit_retry(
    diary: Diary,
) -> None:
    entry = await create_audio(diary.client, private=True)
    await diary.client.post(
        f"/api/v1/entries/{entry['id']}/privacy", json={"private": False}
    )
    # Un-marking alone never starts external processing.
    await diary.worker.run_once()
    assert diary.transcriber.calls == []
    explicit = await diary.client.post(f"/api/v1/entries/{entry['id']}/retranscribe")
    assert explicit.status_code == 202
    await diary.worker.run_once()
    assert len(diary.transcriber.calls) == 1


async def test_private_extraction_items_leave_the_ordinary_index(
    diary: Diary,
) -> None:
    entry = await create_manual(diary.client)
    item_id = await _insert_item(diary, entry["id"])

    await diary.client.post(f"/api/v1/extractions/{item_id}/private")
    ordinary = (
        await diary.client.get("/api/v1/extractions", params={"entry_id": entry["id"]})
    ).json()
    assert ordinary["items"] == []
    explicit = (
        await diary.client.get(
            "/api/v1/extractions", params={"entry_id": entry["id"], "private": True}
        )
    ).json()
    assert [item["id"] for item in explicit["items"]] == [item_id]


async def test_private_entry_cannot_be_exported_as_plain_text(diary: Diary) -> None:
    await diary.client.post(
        "/api/v1/entries",
        data={"title": "Private", "transcript": "hidden words", "private": "true"},
    )
    text = (await diary.client.get("/api/v1/export.txt")).text
    assert "hidden words" not in text


async def test_worker_shuts_down_gracefully_with_a_running_loop(tmp_path) -> None:
    from anotherme_app_sdk import AppDatabase
    from conftest import make_config
    from diary_app.main import build_app

    database = AppDatabase(tmp_path / "diary.db")
    app = build_app(
        config=make_config(tmp_path),
        db=database,
        static_dir=None,
        worker_enabled=True,
        poll_seconds=0.01,
    )
    async with app.router.lifespan_context(app):
        assert app.state.diary_worker.is_running
    assert not app.state.diary_worker.is_running
    await database.close()


async def test_private_item_is_terminal_for_ordinary_transitions(diary: Diary) -> None:
    entry = await create_manual(diary.client)
    item_id = await _insert_item(diary, entry["id"])
    assert (
        await diary.client.post(f"/api/v1/extractions/{item_id}/private")
    ).status_code == 200
    for action in ("accept", "reject"):
        response = await diary.client.post(f"/api/v1/extractions/{item_id}/{action}")
        assert response.status_code == 409, action


async def test_private_entry_items_leave_the_ordinary_extraction_list(
    diary: Diary,
) -> None:
    entry = await create_manual(diary.client)
    item_id = await _insert_item(diary, entry["id"])
    await diary.client.post(
        f"/api/v1/entries/{entry['id']}/privacy", json={"private": True}
    )
    ordinary = (
        await diary.client.get("/api/v1/extractions", params={"entry_id": entry["id"]})
    ).json()
    assert ordinary["items"] == []
    explicit = (
        await diary.client.get(
            "/api/v1/extractions", params={"entry_id": entry["id"], "private": True}
        )
    ).json()
    assert [item["id"] for item in explicit["items"]] == [item_id]


async def test_worker_never_transcribes_an_entry_that_became_private(
    diary: Diary,
) -> None:
    entry = await create_audio(diary.client)
    await diary.client.post(f"/api/v1/entries/{entry['id']}/retranscribe")
    # Simulate the race: the job is still queued when the entry is already private.
    await diary.db.execute(
        "UPDATE diary_entries SET is_private = 1, processing_state = 'private' WHERE id = ?",
        (entry["id"],),
    )

    await diary.worker.run_once()
    assert diary.transcriber.calls == []
    jobs = await diary.db.fetch_all("SELECT state FROM transcription_jobs")
    assert [row["state"] for row in jobs] == ["cancelled"]


async def test_leaving_the_private_area_clears_a_stale_error(diary: Diary) -> None:
    entry = await create_audio(diary.client)
    await diary.client.post(f"/api/v1/entries/{entry['id']}/retranscribe")
    diary.transcriber.fail = True
    await diary.worker.run_once()
    failed = (await diary.client.get(f"/api/v1/entries/{entry['id']}")).json()
    assert failed["error_code"] == "PROVIDER_FAILED"

    await diary.client.post(
        f"/api/v1/entries/{entry['id']}/privacy", json={"private": True}
    )
    unmarked = await diary.client.post(
        f"/api/v1/entries/{entry['id']}/privacy", json={"private": False}
    )
    assert unmarked.json()["entry"]["error_code"] is None


async def test_worker_never_calls_out_when_privacy_changed_after_its_read(
    diary: Diary, monkeypatch: pytest.MonkeyPatch
) -> None:
    from uuid import UUID

    entry = await create_audio(diary.client)
    await diary.client.post(f"/api/v1/entries/{entry['id']}/retranscribe")
    repository = diary.app.state.diary_service.repository
    stale = (await repository.get_entry(UUID(entry["id"]))).model_copy(
        update={"is_private": False}
    )
    await diary.db.execute(
        "UPDATE diary_entries SET is_private = 1 WHERE id = ?", (entry["id"],)
    )

    async def stale_once(_entry_id):
        return stale

    monkeypatch.setattr(repository, "get_entry", stale_once)
    await diary.worker.run_once()

    # The claim is one conditional statement: the stale read cannot send private audio out.
    assert diary.transcriber.calls == []


async def test_handoff_refuses_when_privacy_changed_after_its_last_read(
    diary: Diary, monkeypatch: pytest.MonkeyPatch
) -> None:
    from uuid import UUID

    from test_diary_api import _insert_item

    entry = await create_manual(diary.client)
    item_id = await _insert_item(diary, entry["id"])
    assert (
        await diary.client.post(f"/api/v1/extractions/{item_id}/accept")
    ).status_code == 200
    calls: list[dict] = []

    class RecordingCore:
        async def run_chat(self, **kwargs):
            calls.append(kwargs)
            return {"run_id": "r", "status": "complete", "content": ""}

    diary.app.state.diary_service.core = RecordingCore()
    repository = diary.app.state.diary_service.repository
    await diary.db.execute(
        "UPDATE diary_entries SET is_private = 1 WHERE id = ?", (entry["id"],)
    )
    stale = (await repository.get_entry(UUID(entry["id"]))).model_copy(
        update={"is_private": False}
    )

    async def stale_once(_entry_id):
        return stale

    monkeypatch.setattr(repository, "get_entry", stale_once)
    response = await diary.client.post(
        f"/api/v1/entries/{entry['id']}/handoff", json={"item_ids": [item_id]}
    )

    assert response.status_code == 409
    assert calls == []
