from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient

from conftest import Diary, wav_bytes
from diary_app.repository import DiaryRepository

pytestmark = pytest.mark.anyio

PROXY_TOKEN = "proxy-token-not-secret"


async def create_audio(
    client: AsyncClient,
    *,
    title: str = "Voice note",
    private: bool = False,
    audio_retained: bool = True,
) -> dict:
    response = await client.post(
        "/api/v1/entries",
        data={
            "title": title,
            "private": "true" if private else "false",
            "audio_retained": "true" if audio_retained else "false",
        },
        files={"audio": ("note.wav", wav_bytes(), "audio/wav")},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def create_manual(
    client: AsyncClient, text: str = "I met Ada today", *, title: str = "Manual"
) -> dict:
    response = await client.post(
        "/api/v1/entries", data={"title": title, "transcript": text}
    )
    assert response.status_code == 201, response.text
    return response.json()


async def test_manual_entry_is_ready_with_first_revision(client: AsyncClient) -> None:
    entry = await create_manual(client)

    assert entry["processing_state"] == "ready"
    assert entry["transcript_revision"] == 1
    assert entry["is_private"] is False
    assert entry["audio_path"] is None
    assert entry["source"] is None

    revisions = await client.get(f"/api/v1/entries/{entry['id']}/revisions")
    assert revisions.status_code == 200
    assert [item["actor"] for item in revisions.json()["items"]] == ["user"]
    assert revisions.json()["items"][0]["text"] == "I met Ada today"


async def test_upload_is_stored_by_content_hash_not_filename(diary: Diary) -> None:
    audio = wav_bytes(b"\x01\x02\x03")
    response = await diary.client.post(
        "/api/v1/entries",
        data={"title": "Upload"},
        files={"audio": ("../../etc/evil.wav", audio, "audio/wav")},
    )
    assert response.status_code == 201, response.text
    entry = response.json()

    assert entry["processing_state"] == "uploaded"
    assert entry["transcript_revision"] == 0
    assert entry["source"]["original_filename"] == "../../etc/evil.wav"
    assert entry["source"]["mime"] == "audio/wav"
    assert entry["source"]["bytes"] == len(audio)
    path = entry["audio_path"]
    assert "/" not in path and ".." not in path
    assert path.endswith(".wav")
    stored = diary.db.path.parent / "audio" / path
    assert stored.read_bytes() == audio
    assert not (diary.db.path.parent.parent / "etc").exists()


async def test_identical_uploads_do_not_share_one_audio_file(diary: Diary) -> None:
    first = await create_audio(diary.client)
    second = await create_audio(diary.client)
    assert first["audio_path"] != second["audio_path"]
    first_stored = diary.db.path.parent / "audio" / first["audio_path"]
    second_stored = diary.db.path.parent / "audio" / second["audio_path"]

    deleted = await diary.client.delete(f"/api/v1/entries/{first['id']}")

    assert deleted.status_code == 204
    assert not first_stored.exists()
    assert second_stored.exists()


async def test_upload_rejects_disguised_non_audio(diary: Diary) -> None:
    response = await diary.client.post(
        "/api/v1/entries",
        data={"title": "Fake"},
        files={"audio": ("note.wav", b"this is not audio", "audio/wav")},
    )
    assert response.status_code == 422
    audio_dir = diary.db.path.parent / "audio"
    assert not audio_dir.exists() or list(audio_dir.iterdir()) == []


async def test_upload_respects_the_size_limit(diary_factory) -> None:
    client, _app = await diary_factory("small-limit", max_audio_bytes=1024)
    response = await client.post(
        "/api/v1/entries",
        data={"title": "Too big"},
        files={"audio": ("note.wav", wav_bytes(b"\x00" * 2048), "audio/wav")},
    )
    assert response.status_code == 413


async def test_upload_accepts_the_exact_default_size_limit(diary: Diary) -> None:
    audio = wav_bytes()
    audio += b"\x00" * (25 * 1024 * 1024 - len(audio))
    response = await diary.client.post(
        "/api/v1/entries",
        data={"title": "Exact limit"},
        files={"audio": ("note.wav", audio, "audio/wav")},
    )
    assert response.status_code == 201, response.text
    assert response.json()["source"]["bytes"] == 25 * 1024 * 1024


async def test_upload_rejects_one_byte_over_the_default_size_limit(diary: Diary) -> None:
    audio = wav_bytes()
    audio += b"\x00" * (25 * 1024 * 1024 + 1 - len(audio))
    response = await diary.client.post(
        "/api/v1/entries",
        data={"title": "One byte too big"},
        files={"audio": ("note.wav", audio, "audio/wav")},
    )
    assert response.status_code == 413, response.text
    assert response.json()["detail"]["code"] == "AUDIO_TOO_LARGE"
    jobs = await diary.db.fetch_all("SELECT COUNT(*) AS n FROM transcription_jobs")
    assert jobs[0]["n"] == 0
    assert diary.transcriber.calls == []


async def test_entry_needs_audio_or_transcript(client: AsyncClient) -> None:
    response = await client.post("/api/v1/entries", data={"title": "Empty"})
    assert response.status_code == 422


async def test_audio_retention_defaults_to_keep_and_removal_is_explicit(
    diary: Diary,
) -> None:
    entry = await create_audio(diary.client)
    stored = diary.db.path.parent / "audio" / entry["audio_path"]
    assert entry["audio_retained"] is True
    assert stored.exists()

    response = await diary.client.patch(
        f"/api/v1/entries/{entry['id']}", json={"audio_retained": False}
    )
    assert response.status_code == 200
    assert response.json()["audio_retained"] is False
    assert response.json()["audio_path"] is None
    assert not stored.exists()


async def test_refused_patch_keeps_the_recording(diary: Diary) -> None:
    entry = await create_audio(diary.client)
    stored = diary.db.path.parent / "audio" / entry["audio_path"]

    response = await diary.client.patch(
        f"/api/v1/entries/{entry['id']}",
        json={"audio_retained": False, "timezone": "Not/AZone"},
    )

    assert response.status_code == 422
    assert stored.exists()
    unchanged = (await diary.client.get(f"/api/v1/entries/{entry['id']}")).json()
    assert unchanged["audio_path"] == entry["audio_path"]
    assert unchanged["audio_retained"] is True


async def test_transcript_update_appends_a_revision(client: AsyncClient) -> None:
    entry = await create_manual(client)
    response = await client.post(
        f"/api/v1/entries/{entry['id']}/transcript", json={"text": "Corrected words"}
    )
    assert response.status_code == 200
    assert response.json()["transcript"] == "Corrected words"
    assert response.json()["transcript_revision"] == 2
    revisions = (await client.get(f"/api/v1/entries/{entry['id']}/revisions")).json()
    assert [item["text"] for item in revisions["items"]] == [
        "I met Ada today",
        "Corrected words",
    ]


async def test_transcription_job_runs_once(diary: Diary) -> None:
    entry = await create_audio(diary.client)
    queued = await diary.client.post(f"/api/v1/entries/{entry['id']}/retranscribe")
    assert queued.status_code == 202
    job_key = queued.json()["job_key"]

    again = await diary.client.post(f"/api/v1/entries/{entry['id']}/retranscribe")
    assert again.json()["job_key"] == job_key
    rows = await diary.db.fetch_all("SELECT COUNT(*) AS n FROM transcription_jobs")
    assert rows[0]["n"] == 1

    processed = await diary.worker.run_once()
    assert processed == 1
    updated = (await diary.client.get(f"/api/v1/entries/{entry['id']}")).json()
    assert updated["processing_state"] == "ready"
    assert updated["transcript"] == "Transcribed words"
    assert updated["transcript_revision"] == 1
    assert updated["language"] == "en"
    assert len(diary.transcriber.calls) == 1

    assert await diary.worker.run_once() == 0
    assert len(diary.transcriber.calls) == 1
    revisions = (
        await diary.client.get(f"/api/v1/entries/{entry['id']}/revisions")
    ).json()
    assert len(revisions["items"]) == 1


async def test_transcript_edit_cancels_a_queued_transcription(diary: Diary) -> None:
    entry = await create_audio(diary.client)
    queued = await diary.client.post(
        f"/api/v1/entries/{entry['id']}/retranscribe", json={"model": "model-a"}
    )
    assert queued.status_code == 202
    edited = await diary.client.post(
        f"/api/v1/entries/{entry['id']}/transcript", json={"text": "Corrected words"}
    )
    assert edited.status_code == 200

    processed = await diary.worker.run_once()

    job = await diary.db.fetch_one(
        "SELECT state FROM transcription_jobs WHERE entry_id = ?", (entry["id"],)
    )
    updated = (await diary.client.get(f"/api/v1/entries/{entry['id']}")).json()
    assert updated["transcript"] == "Corrected words"
    assert updated["transcript_revision"] == 1
    assert (processed, job["state"], diary.transcriber.calls) == (0, "cancelled", [])


async def test_new_transcription_model_cancels_a_queued_job(diary: Diary) -> None:
    entry = await create_audio(diary.client)
    for model in ("model-a", "model-b"):
        queued = await diary.client.post(
            f"/api/v1/entries/{entry['id']}/retranscribe", json={"model": model}
        )
        assert queued.status_code == 202

    processed = [await diary.worker.run_once(), await diary.worker.run_once()]

    assert [model for _path, model in diary.transcriber.calls] == ["model-b"]
    jobs = await diary.db.fetch_all(
        "SELECT model, revision, state FROM transcription_jobs "
        "WHERE entry_id = ? ORDER BY model",
        (entry["id"],),
    )
    assert [(row["model"], row["revision"], row["state"]) for row in jobs] == [
        ("model-a", 1, "cancelled"),
        ("model-b", 1, "done"),
    ]
    assert processed == [1, 0]
    updated = (await diary.client.get(f"/api/v1/entries/{entry['id']}")).json()
    assert updated["transcript"] == "Transcribed words"
    assert updated["transcript_revision"] == 1
    assert updated["transcription_model"] == "model-b"
    revisions = (
        await diary.client.get(f"/api/v1/entries/{entry['id']}/revisions")
    ).json()["items"]
    assert [(item["text"], item["model"]) for item in revisions] == [
        ("Transcribed words", "model-b")
    ]


async def test_requeued_model_cancels_a_queued_replacement(diary: Diary) -> None:
    entry = await create_audio(diary.client)
    for model in ("model-a", "model-b", "model-a"):
        queued = await diary.client.post(
            f"/api/v1/entries/{entry['id']}/retranscribe", json={"model": model}
        )
        assert queued.status_code == 202

    processed = [await diary.worker.run_once(), await diary.worker.run_once()]

    assert [model for _path, model in diary.transcriber.calls] == ["model-a"]
    jobs = await diary.db.fetch_all(
        "SELECT model, revision, state, attempts FROM transcription_jobs "
        "WHERE entry_id = ? ORDER BY model",
        (entry["id"],),
    )
    assert [
        (row["model"], row["revision"], row["state"], row["attempts"])
        for row in jobs
    ] == [("model-a", 1, "done", 2), ("model-b", 1, "cancelled", 0)]
    assert processed == [1, 0]
    updated = (await diary.client.get(f"/api/v1/entries/{entry['id']}")).json()
    assert updated["transcript_revision"] == 1
    assert updated["transcription_model"] == "model-a"


async def test_transcript_edit_after_lease_never_reaches_the_provider(
    diary: Diary, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await create_audio(diary.client)
    queued = await diary.client.post(
        f"/api/v1/entries/{entry['id']}/retranscribe", json={"model": "model-a"}
    )
    assert queued.status_code == 202
    original = diary.worker.repository.lease_next_job

    async def lease_then_edit(**kwargs):
        job = await original(**kwargs)
        if job is not None:
            edited = await diary.client.post(
                f"/api/v1/entries/{entry['id']}/transcript",
                json={"text": "Corrected after lease"},
            )
            assert edited.status_code == 200
        return job

    monkeypatch.setattr(diary.worker.repository, "lease_next_job", lease_then_edit)

    assert await diary.worker.run_once() == 1

    job = await diary.db.fetch_one(
        "SELECT state FROM transcription_jobs WHERE entry_id = ?", (entry["id"],)
    )
    updated = (await diary.client.get(f"/api/v1/entries/{entry['id']}")).json()
    assert diary.transcriber.calls == []
    assert job["state"] == "cancelled"
    assert updated["transcript"] == "Corrected after lease"
    assert updated["last_external_disclosure_at"] is None


async def test_model_replacement_after_lease_preserves_the_requeued_job(
    diary: Diary, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await create_audio(diary.client)
    queued = await diary.client.post(
        f"/api/v1/entries/{entry['id']}/retranscribe", json={"model": "model-a"}
    )
    assert queued.status_code == 202
    original = diary.worker.repository.lease_next_job
    raced = False

    async def lease_then_replace(**kwargs):
        nonlocal raced
        job = await original(**kwargs)
        if job is not None and not raced:
            raced = True
            # B supersedes the leased A; asking for A again requeues that same cancelled row.
            for model in ("model-b", "model-a"):
                replaced = await diary.client.post(
                    f"/api/v1/entries/{entry['id']}/retranscribe", json={"model": model}
                )
                assert replaced.status_code == 202
        return job

    monkeypatch.setattr(diary.worker.repository, "lease_next_job", lease_then_replace)

    assert await diary.worker.run_once() == 1

    jobs = await diary.db.fetch_all(
        "SELECT model, state, attempts FROM transcription_jobs "
        "WHERE entry_id = ? ORDER BY model",
        (entry["id"],),
    )
    assert diary.transcriber.calls == []
    assert [(row["model"], row["state"], row["attempts"]) for row in jobs] == [
        ("model-a", "queued", 2),
        ("model-b", "cancelled", 0),
    ]

    # The preserved A lease request is still valid and may run once, without another replacement.
    assert await diary.worker.run_once() == 1
    assert [model for _path, model in diary.transcriber.calls] == ["model-a"]
    job = await diary.db.fetch_one(
        "SELECT state, attempts FROM transcription_jobs WHERE model = 'model-a'"
    )
    assert (job["state"], job["attempts"]) == ("done", 3)


async def test_a_cancelled_transcription_job_is_requeued(diary: Diary) -> None:
    """A job cancelled by a privacy toggle must run again once the entry is public again."""
    entry = await create_audio(diary.client)
    first = await diary.client.post(f"/api/v1/entries/{entry['id']}/retranscribe")
    assert first.status_code == 202
    await diary.db.execute("UPDATE transcription_jobs SET state = 'cancelled'")

    again = await diary.client.post(f"/api/v1/entries/{entry['id']}/retranscribe")
    assert again.status_code == 202
    assert again.json()["state"] == "queued"
    rows = await diary.db.fetch_all("SELECT state FROM transcription_jobs")
    assert [row["state"] for row in rows] == ["queued"]
    assert await diary.worker.run_once() == 1


@pytest.mark.parametrize(
    "fields",
    [{"transcript": "Kept words"}, {"private": "true"}],
    ids=["text-present", "private"],
)
async def test_unretained_audio_is_discarded_when_no_job_will_run(
    diary: Diary, fields: dict[str, str]
) -> None:
    response = await diary.client.post(
        "/api/v1/entries",
        data={"title": "Discard me", "audio_retained": "false", **fields},
        files={"audio": ("note.wav", wav_bytes(), "audio/wav")},
    )
    assert response.status_code == 201, response.text
    entry = response.json()

    assert entry["audio_path"] is None
    audio_dir = diary.db.path.parent / "audio"
    assert not audio_dir.exists() or list(audio_dir.iterdir()) == []
    audio = await diary.client.get(f"/api/v1/entries/{entry['id']}/audio")
    assert audio.status_code == 404


async def test_audio_is_discarded_after_transcription_when_not_retained(
    diary: Diary,
) -> None:
    entry = await create_audio(diary.client, audio_retained=False)
    stored = diary.db.path.parent / "audio" / entry["audio_path"]
    assert stored.exists()
    await diary.client.post(f"/api/v1/entries/{entry['id']}/retranscribe")

    assert await diary.worker.run_once() == 1

    updated = (await diary.client.get(f"/api/v1/entries/{entry['id']}")).json()
    assert updated["transcript"] == "Transcribed words"
    assert updated["audio_path"] is None
    assert not stored.exists()


@pytest.mark.parametrize(
    "lease_expires_at",
    ["2000-01-01T00:00:00+00:00", "2999-01-01T00:00:00+00:00"],
    ids=["expired", "not-yet-expired"],
)
async def test_start_recovers_surviving_leases_without_provider_retry(
    diary: Diary, lease_expires_at: str
) -> None:
    entry = await create_audio(diary.client)
    await diary.client.post(f"/api/v1/entries/{entry['id']}/retranscribe")
    await diary.db.execute(
        "UPDATE transcription_jobs SET state = 'leased', attempts = 1, "
        "lease_expires_at = ? WHERE entry_id = ?",
        (lease_expires_at, entry["id"]),
    )

    await diary.worker.start()
    await diary.worker.stop()
    processed = await diary.worker.run_once()

    job = await diary.db.fetch_one(
        "SELECT * FROM transcription_jobs WHERE entry_id = ?", (entry["id"],)
    )
    updated = (await diary.client.get(f"/api/v1/entries/{entry['id']}")).json()
    assert diary.transcriber.calls == []
    assert processed == 0
    assert job["state"] == "failed"
    assert job["error_code"] == "TRANSCRIPTION_OUTCOME_UNKNOWN"
    assert job["attempts"] == 1
    assert job["lease_expires_at"] is None
    assert updated["processing_state"] == "failed"
    assert updated["error_code"] == "TRANSCRIPTION_OUTCOME_UNKNOWN"

    retried = await diary.client.post(f"/api/v1/entries/{entry['id']}/retry")
    assert retried.status_code == 202
    assert retried.json()["state"] == "queued"
    job = await diary.db.fetch_one(
        "SELECT * FROM transcription_jobs WHERE entry_id = ?", (entry["id"],)
    )
    assert job["state"] == "queued"
    assert job["attempts"] == 2
    assert diary.transcriber.calls == []

    assert await diary.worker.run_once() == 1
    updated = (await diary.client.get(f"/api/v1/entries/{entry['id']}")).json()
    assert updated["processing_state"] == "ready"
    assert len(diary.transcriber.calls) == 1


async def test_failed_transcription_is_visible_and_retryable(diary: Diary) -> None:
    entry = await create_audio(diary.client)
    await diary.client.post(f"/api/v1/entries/{entry['id']}/retranscribe")
    diary.transcriber.fail = True
    await diary.worker.run_once()

    failed = (await diary.client.get(f"/api/v1/entries/{entry['id']}")).json()
    assert failed["processing_state"] == "failed"
    assert failed["error_code"] == "PROVIDER_FAILED"

    diary.transcriber.fail = False
    retried = await diary.client.post(f"/api/v1/entries/{entry['id']}/retry")
    assert retried.status_code == 202
    assert await diary.worker.run_once() == 1
    ready = (await diary.client.get(f"/api/v1/entries/{entry['id']}")).json()
    assert ready["processing_state"] == "ready"


async def test_retry_after_a_transcript_edit_runs_for_the_current_revision(
    diary: Diary,
) -> None:
    entry = await create_audio(diary.client)
    await diary.client.post(f"/api/v1/entries/{entry['id']}/retranscribe")
    diary.transcriber.fail = True
    await diary.worker.run_once()
    failed = (await diary.client.get(f"/api/v1/entries/{entry['id']}")).json()
    assert failed["processing_state"] == "failed"

    # The user corrects the transcript while the transcription job is failed.
    edited = await diary.client.post(
        f"/api/v1/entries/{entry['id']}/transcript", json={"text": "Corrected words"}
    )
    assert edited.json()["transcript_revision"] == 1

    diary.transcriber.fail = False
    retried = await diary.client.post(f"/api/v1/entries/{entry['id']}/retry")
    assert retried.status_code == 202
    assert retried.json()["state"] == "queued"

    assert await diary.worker.run_once() == 1

    updated = (await diary.client.get(f"/api/v1/entries/{entry['id']}")).json()
    assert updated["processing_state"] == "ready"
    assert updated["transcript"] == "Transcribed words"
    assert updated["transcript_revision"] == 2
    assert updated["last_external_disclosure_at"] is not None
    latest = await diary.db.fetch_one(
        "SELECT state, revision FROM transcription_jobs ORDER BY revision DESC LIMIT 1"
    )
    assert (latest["revision"], latest["state"]) == (2, "done")


async def test_retry_cancels_a_stale_queued_job(diary: Diary) -> None:
    entry = await create_audio(diary.client)
    await diary.client.post(f"/api/v1/entries/{entry['id']}/retranscribe")
    # The transcript moves on, so the queued job now targets an older revision.
    await diary.client.post(
        f"/api/v1/entries/{entry['id']}/transcript", json={"text": "Corrected words"}
    )

    retried = await diary.client.post(f"/api/v1/entries/{entry['id']}/retry")
    assert retried.status_code == 202

    rows = await diary.db.fetch_all(
        "SELECT revision, state FROM transcription_jobs WHERE entry_id = ? ORDER BY revision",
        (entry["id"],),
    )
    assert [(row["revision"], row["state"]) for row in rows] == [
        (1, "cancelled"),
        (2, "queued"),
    ]


async def test_disclosure_stamp_does_not_revert_a_later_edit(diary: Diary) -> None:
    entry = await create_audio(diary.client)
    repository = DiaryRepository(diary.db)
    stale = await repository.get_entry(UUID(entry["id"]))
    assert stale is not None
    await diary.client.post(
        f"/api/v1/entries/{entry['id']}/transcript", json={"text": "Edited later"}
    )

    # Other disclosure flows still update only disclosure fields from an earlier entry read.
    claimed = await repository.claim_external_disclosure(stale.id, datetime.now(UTC))
    assert claimed is True

    fresh = (await diary.client.get(f"/api/v1/entries/{entry['id']}")).json()
    assert fresh["transcript"] == "Edited later"
    assert fresh["last_external_disclosure_at"] is not None


async def test_a_failed_transcription_still_records_the_disclosure(
    diary: Diary,
) -> None:
    entry = await create_audio(diary.client)
    await diary.client.post(f"/api/v1/entries/{entry['id']}/retranscribe")
    diary.transcriber.fail = True
    await diary.worker.run_once()

    failed = (await diary.client.get(f"/api/v1/entries/{entry['id']}")).json()
    assert failed["processing_state"] == "failed"
    assert failed["last_external_disclosure_at"] is not None


async def test_a_discarded_transcription_result_leaves_a_truthful_state(
    diary: Diary, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await create_audio(diary.client)
    await diary.client.post(f"/api/v1/entries/{entry['id']}/retranscribe")
    original = diary.transcriber.transcribe

    async def edit_while_transcribing(audio_path, model):
        # An edit can win after the lease and provider call: the worker must not store stale text.
        response = await diary.client.post(
            f"/api/v1/entries/{entry['id']}/transcript",
            json={"text": "Corrected words"},
        )
        assert response.status_code == 200
        return await original(audio_path, model)

    monkeypatch.setattr(diary.transcriber, "transcribe", edit_while_transcribing)
    assert await diary.worker.run_once() == 1

    updated = (await diary.client.get(f"/api/v1/entries/{entry['id']}")).json()
    assert updated["processing_state"] == "ready"
    assert updated["transcript"] == "Corrected words"


async def test_audio_playback_supports_range_requests(diary: Diary) -> None:
    audio = wav_bytes(b"\x01\x02\x03\x04\x05\x06\x07\x08")
    response = await diary.client.post(
        "/api/v1/entries",
        data={"title": "Play"},
        files={"audio": ("note.wav", audio, "audio/wav")},
    )
    entry = response.json()
    url = f"/api/v1/entries/{entry['id']}/audio"

    full = await diary.client.get(url)
    assert full.status_code == 200
    assert full.content == audio

    partial = await diary.client.get(url, headers={"Range": "bytes=0-3"})
    assert partial.status_code == 206
    assert partial.content == audio[:4]
    assert partial.headers["content-range"] == f"bytes 0-3/{len(audio)}"


async def test_export_json_has_everything_and_txt_excludes_private(
    diary: Diary,
) -> None:
    public = await create_manual(diary.client, "public words", title="Public")
    private = await diary.client.post(
        "/api/v1/entries",
        data={"title": "Private", "transcript": "private words", "private": "true"},
    )
    assert private.status_code == 201

    document = (await diary.client.get("/api/v1/export.json")).json()
    assert document["version"] == 1
    by_title = {item["title"]: item for item in document["entries"]}
    assert by_title["Public"]["transcript"] == "public words"
    # The ordinary export is not a private-area bypass; the explicit one includes it.
    assert "Private" not in by_title
    # The explicit private-area export is the full backup (public and private).
    private_document = (await diary.client.get("/api/v1/private/export.json")).json()
    assert {item["title"] for item in private_document["entries"]} == {"Public", "Private"}

    text = (await diary.client.get("/api/v1/export.txt")).text
    assert "public words" in text
    assert "private words" not in text
    assert public["id"] in text


async def test_text_export_is_not_truncated(diary: Diary) -> None:
    total = 1005
    async with diary.db.transaction() as connection:
        for index in range(total):
            stamp = f"2026-01-01T00:{index // 60:02d}:{index % 60:02d}+00:00"
            await connection.execute(
                "INSERT INTO diary_entries "
                "(id, title, recorded_at, processing_state, created_at, updated_at) "
                "VALUES (?, ?, ?, 'ready', ?, ?)",
                (str(uuid4()), f"entry {index}", stamp, stamp, stamp),
            )

    text = (await diary.client.get("/api/v1/export.txt")).text

    assert sum(1 for line in text.splitlines() if line.startswith("[")) == total


async def test_internal_endpoints_require_proxy_token(client: AsyncClient) -> None:
    assert (await client.get("/internal/config")).status_code == 401
    headers = {"Authorization": f"Bearer {PROXY_TOKEN}"}
    config = await client.get("/internal/config", headers=headers)
    assert config.status_code == 200
    assert config.json()["app_id"] == "io.anotherme.diary"
    migrations = await client.get("/internal/migrations", headers=headers)
    assert migrations.json()["applied"] == ["0001_initial", "0002_extraction_state"]


async def test_extraction_state_transitions(diary: Diary) -> None:
    entry = await create_manual(diary.client)
    item_id = await _insert_item(diary, entry["id"], text="Call Ada")

    accepted = await diary.client.post(f"/api/v1/extractions/{item_id}/accept")
    assert accepted.status_code == 200
    assert accepted.json()["state"] == "accepted"

    edited = await diary.client.post(
        f"/api/v1/extractions/{item_id}/edit", json={"text": "Call Ada tomorrow"}
    )
    assert edited.json()["state"] == "edited"
    assert edited.json()["text"] == "Call Ada tomorrow"

    rejected = await diary.client.post(f"/api/v1/extractions/{item_id}/reject")
    assert rejected.json()["state"] == "rejected"

    private = await diary.client.post(f"/api/v1/extractions/{item_id}/private")
    assert private.json()["state"] == "private"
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


async def _insert_item(diary: Diary, entry_id: str, text: str = "item") -> str:
    item_id = str(uuid4())
    await diary.db.execute(
        "INSERT INTO extracted_items (id, entry_id, kind, text, normalized_json, "
        "source_passage, passage_start, passage_end, confidence, state, revision, "
        "created_at, updated_at) VALUES (?, ?, 'commitment', ?, '{}', ?, 0, ?, 0.5, "
        "'proposed', 1, '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')",
        (item_id, entry_id, text, text, len(text)),
    )
    return item_id


async def test_enqueue_reuses_a_job_created_concurrently(
    diary: Diary, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await create_audio(diary.client)
    first = await diary.client.post(f"/api/v1/entries/{entry['id']}/retranscribe")
    assert first.status_code == 202, first.text
    repository = diary.app.state.diary_service.repository
    original = repository.get_job_by_key
    calls = 0

    async def stale_once(job_key: str):
        nonlocal calls
        calls += 1
        # The first read misses, as if another request committed the job just after it.
        return None if calls == 1 else await original(job_key)

    monkeypatch.setattr(repository, "get_job_by_key", stale_once)
    second = await diary.client.post(f"/api/v1/entries/{entry['id']}/retranscribe")
    assert second.status_code == 202, second.text
    assert second.json()["state"] in {"queued", "leased"}


async def test_a_patch_keeps_a_transcript_committed_meanwhile(
    diary: Diary, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await create_manual(diary.client, "draft words")
    repository = diary.app.state.diary_service.repository
    original = repository.get_entry
    fired = False

    async def racy_get(entry_id):
        nonlocal fired
        row = await original(entry_id)
        if not fired:
            fired = True
            # Another writer commits between the service's read and its write.
            await diary.db.execute(
                "UPDATE diary_entries SET transcript = 'worker text', transcript_revision = 2 "
                "WHERE id = ?",
                (str(entry_id),),
            )
        return row

    monkeypatch.setattr(repository, "get_entry", racy_get)
    response = await diary.client.patch(
        f"/api/v1/entries/{entry['id']}", json={"title": "Renamed"}
    )

    assert response.status_code == 200, response.text
    fresh = await repository.get_entry(UUID(entry["id"]))
    assert fresh.title == "Renamed"
    assert fresh.transcript == "worker text"
    assert fresh.transcript_revision == 2


async def test_discarding_audio_cancels_its_jobs_and_ends_the_queue_state(
    diary: Diary,
) -> None:
    entry = await create_audio(diary.client)
    assert (
        await diary.client.post(f"/api/v1/entries/{entry['id']}/retranscribe")
    ).status_code == 202

    patched = await diary.client.patch(
        f"/api/v1/entries/{entry['id']}", json={"audio_retained": False}
    )

    assert patched.status_code == 200, patched.text
    jobs = await diary.db.fetch_all("SELECT state FROM transcription_jobs")
    assert [row["state"] for row in jobs] == ["cancelled"]
    fresh = (await diary.client.get(f"/api/v1/entries/{entry['id']}")).json()
    assert fresh["processing_state"] != "queued"
    assert fresh["audio_path"] is None


async def test_a_missing_audio_file_fails_the_entry_not_only_the_job(diary: Diary) -> None:
    entry = await create_audio(diary.client)
    await diary.client.post(f"/api/v1/entries/{entry['id']}/retranscribe")
    service = diary.app.state.diary_service
    (service.audio_dir / entry["audio_path"]).unlink()

    await diary.worker.run_once()

    fresh = (await diary.client.get(f"/api/v1/entries/{entry['id']}")).json()
    assert fresh["processing_state"] == "failed"
    assert fresh["error_code"] == "AUDIO_MISSING"


async def test_a_transcript_edit_advances_the_revision_of_a_row_changed_meanwhile(
    diary: Diary, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await create_manual(diary.client, "first words")
    repository = diary.app.state.diary_service.repository
    original = repository.get_entry
    fired = False

    async def racy_get(entry_id):
        nonlocal fired
        row = await original(entry_id)
        if not fired:
            fired = True
            await diary.db.execute(
                "UPDATE diary_entries SET transcript = 'worker text', transcript_revision = 2 "
                "WHERE id = ?",
                (str(entry_id),),
            )
        return row

    monkeypatch.setattr(repository, "get_entry", racy_get)
    response = await diary.client.post(
        f"/api/v1/entries/{entry['id']}/transcript", json={"text": "edited words"}
    )

    assert response.status_code == 200, response.text
    assert response.json()["transcript"] == "edited words"
    # The increment happens in the statement, so the concurrent revision is not overwritten.
    assert response.json()["transcript_revision"] == 3


async def test_a_discard_keeps_a_transcript_committed_meanwhile(
    diary: Diary, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await create_audio(diary.client)
    repository = diary.app.state.diary_service.repository
    original = repository.get_entry
    fired = False

    async def racy_get(entry_id):
        nonlocal fired
        row = await original(entry_id)
        if not fired:
            fired = True
            await diary.db.execute(
                "UPDATE diary_entries SET transcript = 'worker text', transcript_revision = 1 "
                "WHERE id = ?",
                (str(entry_id),),
            )
        return row

    monkeypatch.setattr(repository, "get_entry", racy_get)
    response = await diary.client.patch(
        f"/api/v1/entries/{entry['id']}", json={"audio_retained": False}
    )

    assert response.status_code == 200, response.text
    # The terminal state is computed from the stored row, not from the snapshot before the write.
    assert response.json()["processing_state"] == "ready"


async def test_a_patch_of_an_entry_deleted_meanwhile_is_404(
    diary: Diary, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await create_manual(diary.client)
    repository = diary.app.state.diary_service.repository
    original = repository.get_entry
    fired = False

    async def racy_get(entry_id):
        nonlocal fired
        row = await original(entry_id)
        if not fired:
            fired = True
            await diary.db.execute(
                "DELETE FROM diary_entries WHERE id = ?", (str(entry_id),)
            )
        return row

    monkeypatch.setattr(repository, "get_entry", racy_get)
    response = await diary.client.patch(
        f"/api/v1/entries/{entry['id']}", json={"title": "Renamed"}
    )

    assert response.status_code == 404


async def test_a_transcript_edit_of_an_entry_deleted_meanwhile_is_404(
    diary: Diary, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await create_manual(diary.client)
    repository = diary.app.state.diary_service.repository
    original = repository.get_entry
    fired = False

    async def racy_get(entry_id):
        nonlocal fired
        row = await original(entry_id)
        if not fired:
            fired = True
            await diary.db.execute(
                "DELETE FROM diary_entries WHERE id = ?", (str(entry_id),)
            )
        return row

    monkeypatch.setattr(repository, "get_entry", racy_get)
    response = await diary.client.post(
        f"/api/v1/entries/{entry['id']}/transcript", json={"text": "edited"}
    )

    assert response.status_code == 404


async def test_search_returns_normalized_items_and_never_a_private_one(client: AsyncClient) -> None:
    public = await create_manual(client, "I met Ada today", title="Public note")
    private = await client.post(
        "/api/v1/entries",
        data={"title": "Private note", "transcript": "I met Ada secretly", "private": "true"},
    )
    assert private.status_code == 201
    response = await client.get("/api/v1/search", params={"q": "Ada"})
    assert response.status_code == 200
    items = response.json()["items"]
    ids = [item["id"] for item in items]
    assert public["id"] in ids
    assert private.json()["id"] not in ids
    assert all({"id", "title", "detail"} <= set(item) for item in items)


async def test_an_oversized_optional_model_body_is_refused(diary: Diary) -> None:
    """The tiny optional body is bounded while it is read, not after it is buffered."""
    entry = await create_audio(diary.client)

    async def chunks():
        for _ in range(2):
            yield b"x" * 4096

    response = await diary.client.post(
        f"/api/v1/entries/{entry['id']}/retranscribe", content=chunks()
    )
    assert response.status_code == 413
