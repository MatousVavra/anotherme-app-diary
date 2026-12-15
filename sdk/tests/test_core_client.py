"""CoreClient against an httpx2 MockTransport: exact auth, bounded parsing, safe errors."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest

from anotherme_app_sdk import Config, CoreClient, CoreError
from anotherme_app_sdk import core_client as core_client_module

APP_ID = "com.example.notes"
CORE_URL = "http://core:8000"
APP_TOKEN = "app-token-value"
PROXY_TOKEN = "proxy-token-value"
ROOT_PATH = "/apps/com.example.notes/"
SECRET = "sk-live-provider-secret-must-not-leak"

Handler = Callable[[httpx.Request], httpx.Response]


def make_config() -> Config:
    return Config(
        app_id=APP_ID,
        core_url=CORE_URL,
        app_token=APP_TOKEN,
        proxy_token=PROXY_TOKEN,
        root_path=ROOT_PATH,
        data_dir=Path("/data"),
    )


def make_client(
    handler: Handler, requests: list[httpx.Request] | None = None
) -> tuple[CoreClient, dict[str, Any]]:
    recorded = requests if requests is not None else []
    captured: dict[str, Any] = {}

    def recording(request: httpx.Request) -> httpx.Response:
        recorded.append(request)
        return handler(request)

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        captured.update(kwargs)
        return httpx.AsyncClient(transport=httpx.MockTransport(recording), **kwargs)

    return CoreClient(make_config(), http_client_factory=factory), captured


def completion_payload() -> dict[str, Any]:
    return {
        "model": "00000000-0000-0000-0000-000000000001",
        "messages": [{"role": "user", "content": "hello"}],
    }


@pytest.mark.anyio
async def test_models_sends_only_the_app_token() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"id": "model", "object": "model"}]})

    client, options = make_client(handler, requests)

    result = await client.models()

    assert result == {"data": [{"id": "model", "object": "model"}]}
    assert len(requests) == 1
    request = requests[0]
    assert request.method == "GET"
    assert str(request.url) == f"{CORE_URL}/internal/v1/models"
    assert request.headers["authorization"] == f"Bearer {APP_TOKEN}"
    assert PROXY_TOKEN not in str(request.headers)
    assert request.content == b""
    assert options["follow_redirects"] is False
    assert isinstance(options["timeout"], httpx.Timeout)
    # A completion can outlive a short request timeout; only the read phase is long.
    assert options["timeout"].read == 300.0
    assert options["timeout"].connect == 30.0


@pytest.mark.anyio
async def test_chat_completions_returns_the_parsed_object() -> None:
    requests: list[httpx.Request] = []
    answer = {
        "id": "chat-1",
        "object": "chat.completion",
        "choices": [
            {"index": 0, "message": {"role": "assistant", "content": "hi"}}
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=answer)

    client, _ = make_client(handler, requests)

    assert await client.chat_completions(completion_payload()) == answer
    sent = json.loads(requests[0].content)
    assert sent == {**completion_payload(), "stream": False}
    assert requests[0].headers["authorization"] == f"Bearer {APP_TOKEN}"


@pytest.mark.anyio
async def test_streaming_yields_parsed_chunks_until_done() -> None:
    requests: list[httpx.Request] = []
    first = {
        "id": "chat-1",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": {"content": "he"}}],
    }
    second = {
        "id": "chat-1",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": {"content": "llo"}}],
    }
    body = (
        f"data: {json.dumps(first)}\n\n"
        f"data: {json.dumps(second)}\n\n"
        "data: [DONE]\n\n"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=body.encode(), headers={"content-type": "text/event-stream"}
        )

    client, _ = make_client(handler, requests)
    iterator = await client.chat_completions(completion_payload(), stream=True)

    assert isinstance(iterator, AsyncIterator)
    chunks = [chunk async for chunk in iterator]

    assert [chunk["choices"][0]["delta"]["content"] for chunk in chunks] == ["he", "llo"]
    sent = json.loads(requests[0].content)
    assert sent["stream"] is True
    assert requests[0].headers["accept"] == "text/event-stream"


@pytest.mark.anyio
async def test_redirects_are_not_followed() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "http://elsewhere.invalid/"})

    client, _ = make_client(handler, requests)

    with pytest.raises(CoreError) as info:
        await client.models()

    assert info.value.status == 302
    assert len(requests) == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("status", "detail"),
    [
        (400, {"code": "INVALID_REQUEST", "message": "The request is invalid"}),
        (401, {"code": "UNAUTHENTICATED", "message": "A bearer token is required"}),
        (409, {"code": "BUDGET_EXCEEDED", "message": "No budget remains"}),
        (500, {"code": "INTERNAL_ERROR", "message": "The server failed"}),
    ],
)
async def test_error_mapping_uses_only_safe_detail(
    status: int, detail: dict[str, str]
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status, json={"detail": detail, "leak": SECRET, "raw": SECRET}
        )

    client, _ = make_client(handler)

    with pytest.raises(CoreError) as info:
        await client.chat_completions(completion_payload())

    error = info.value
    assert error.status == status
    assert error.code == detail["code"]
    assert error.message == detail["message"]
    for rendered in (str(error), repr(error), error.message, error.code):
        assert SECRET not in rendered
        assert APP_TOKEN not in rendered


@pytest.mark.anyio
async def test_plain_string_detail_is_preserved_safely() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "Not Found"})

    client, _ = make_client(handler)

    with pytest.raises(CoreError) as info:
        await client.models()

    assert info.value.status == 404
    assert info.value.message == "Not Found"


@pytest.mark.anyio
async def test_unparseable_error_body_never_quotes_the_body() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, content=f"<html>{SECRET}</html>".encode())

    client, _ = make_client(handler)

    with pytest.raises(CoreError) as info:
        await client.models()

    assert info.value.status == 500
    assert SECRET not in str(info.value)
    assert "<html>" not in str(info.value)


@pytest.mark.anyio
async def test_malformed_success_json_is_a_protocol_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"{not json")

    client, _ = make_client(handler)

    with pytest.raises(CoreError) as info:
        await client.models()

    assert info.value.code == "INVALID_RESPONSE"
    assert "not json" not in str(info.value)


@pytest.mark.anyio
async def test_models_rejects_a_non_list_data_member() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": {"id": "not-a-list"}})

    client, _ = make_client(handler)

    with pytest.raises(CoreError) as info:
        await client.models()

    assert info.value.code == "INVALID_RESPONSE"


@pytest.mark.anyio
async def test_chat_completions_rejects_a_missing_choices_list() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"id": "chat-1", "object": "chat.completion"})

    client, _ = make_client(handler)

    with pytest.raises(CoreError) as info:
        await client.chat_completions(completion_payload())

    assert info.value.code == "INVALID_RESPONSE"


@pytest.mark.anyio
async def test_oversized_success_body_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(core_client_module, "MAX_RESPONSE_BYTES", 64)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": ["x" * 128]})

    client, _ = make_client(handler)

    with pytest.raises(CoreError) as info:
        await client.models()

    assert info.value.code == "RESPONSE_TOO_LARGE"


@pytest.mark.anyio
async def test_oversized_stream_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(core_client_module, "MAX_RESPONSE_BYTES", 32)

    def handler(request: httpx.Request) -> httpx.Response:
        chunk = {"choices": [], "padding": "x" * 128}
        return httpx.Response(
            200,
            content=f"data: {json.dumps(chunk)}\n\n".encode(),
            headers={"content-type": "text/event-stream"},
        )

    client, _ = make_client(handler)
    iterator = await client.chat_completions(completion_payload(), stream=True)

    with pytest.raises(CoreError):
        async for _chunk in iterator:
            pass


@pytest.mark.anyio
async def test_stream_error_frame_becomes_a_safe_core_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        frame = {"error": {"code": "PROVIDER_UNAVAILABLE", "message": "try later"}}
        return httpx.Response(
            200,
            content=f"data: {json.dumps(frame)}\n\n".encode(),
            headers={"content-type": "text/event-stream"},
        )

    client, _ = make_client(handler)
    iterator = await client.chat_completions(completion_payload(), stream=True)

    with pytest.raises(CoreError) as info:
        async for _chunk in iterator:
            pass

    assert info.value.code == "PROVIDER_UNAVAILABLE"
    assert info.value.message == "try later"


@pytest.mark.anyio
async def test_transport_failure_is_a_stable_core_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach {SECRET}")

    client, _ = make_client(handler)

    with pytest.raises(CoreError) as info:
        await client.models()

    assert info.value.code == "CORE_UNAVAILABLE"
    assert SECRET not in str(info.value)


@pytest.mark.anyio
async def test_notify_posts_once_with_the_app_token_and_idempotency_key() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "n1",
                "title": "Dentist",
                "body": "Starts in 15 minutes",
                "kind": "info",
            },
        )

    client, _ = make_client(handler, requests)

    result = await client.notify(
        title="Dentist",
        body="Starts in 15 minutes",
        source_id="evt-1",
        idempotency_key="k-1",
    )

    assert result["id"] == "n1"
    assert len(requests) == 1
    request = requests[-1]
    assert request.method == "POST" and request.url.path == "/internal/v1/notifications"
    assert request.headers["authorization"] == f"Bearer {APP_TOKEN}"
    assert request.headers["idempotency-key"] == "k-1"
    assert json.loads(request.content) == {
        "title": "Dentist",
        "body": "Starts in 15 minutes",
        "kind": "info",
        "source_id": "evt-1",
    }


@pytest.mark.anyio
async def test_notify_refuses_blank_fields_and_sanitizes_core_errors() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"detail": "conflict"})

    client, _ = make_client(handler, requests)

    with pytest.raises(ValueError):
        await client.notify(title=" ", body="x", idempotency_key="k")
    with pytest.raises(ValueError):
        await client.notify(title="x", body="x", idempotency_key="")
    assert requests == []
    with pytest.raises(CoreError) as failure:
        await client.notify(title="x", body="y", idempotency_key="k")
    assert failure.value.status == 409
    assert failure.value.message == "conflict"
    assert SECRET not in str(failure.value)
    assert json.loads(requests[-1].content)["source_id"] is None


@pytest.mark.anyio
async def test_non_mapping_payload_is_refused_before_any_request() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": []})

    client, _ = make_client(handler, requests)

    with pytest.raises(TypeError):
        await client.chat_completions(["not", "a", "mapping"])  # type: ignore[arg-type]
    assert requests == []
