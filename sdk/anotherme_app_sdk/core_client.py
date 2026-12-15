"""Bounded OpenAI-compatible client for Core's internal app API.

Every request authenticates with the application's own gateway token. The proxy token is Core's
credential for calling the application and is never sent outward. Bodies, tokens and transport
exception text never enter an error.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx2 as httpx

from .config import Config

#: Buffered responses and the total SSE stream are capped; one SSE event is capped separately.
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_EVENT_BYTES = 1024 * 1024
MAX_ERROR_BYTES = 64 * 1024
MAX_MESSAGE_CHARS = 500

_SAFE_CODE = re.compile(r"\A[A-Za-z0-9_.-]{1,64}\Z")
_DEFAULT_MESSAGES = {
    400: "Core rejected the request",
    401: "Core authentication failed",
    403: "Core refused the request",
    404: "Core endpoint not found",
    409: "Core reported a conflict",
    422: "Core rejected the request body",
    429: "Core is rate limiting requests",
    500: "Core failed to handle the request",
    502: "Core could not reach its upstream",
    503: "Core is unavailable",
}

HttpClientFactory = Callable[..., httpx.AsyncClient]


class CoreError(RuntimeError):
    """A Core call failed with a stable status, code and already-safe message."""

    def __init__(self, status: int, code: str, message: str) -> None:
        self.status = status
        self.code = code
        self.message = message
        super().__init__(f"Core request failed ({status} {code})")


def _clean_message(value: str) -> str:
    cleaned = "".join(
        character for character in value if character.isprintable() and character != "\r"
    )[:MAX_MESSAGE_CHARS].strip()
    return cleaned or "Core request failed"


class CoreClient:
    def __init__(
        self,
        config: Config,
        *,
        http_client_factory: HttpClientFactory = httpx.AsyncClient,
        timeout: float = 30.0,
    ) -> None:
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or not 0 < timeout <= 300
        ):
            raise ValueError("timeout must be a finite number of seconds in (0, 300]")
        self._config = config
        self._factory = http_client_factory
        self._timeout = float(timeout)

    def _client(self) -> httpx.AsyncClient:
        return self._factory(
            # Only the read phase is long: a model answer takes minutes, while connecting,
            # writing and waiting for a pool slot stay at the configured short timeout.
            timeout=httpx.Timeout(self._timeout, read=300.0),
            follow_redirects=False,
        )

    def _url(self, path: str) -> str:
        return f"{self._config.core_url}{path}"

    def _headers(self, *, stream: bool = False) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._config.app_token}",
            "Accept": "text/event-stream" if stream else "application/json",
        }

    async def models(self) -> dict[str, Any]:
        """The OpenAI-shaped model list visible to this application."""
        payload = await self._request_json("GET", "/internal/v1/models")
        data = payload.get("data")
        if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
            raise self._invalid_response()
        return payload

    async def chat_completions(
        self, payload: dict[str, Any], stream: bool = False
    ) -> dict[str, Any] | AsyncIterator[dict[str, Any]]:
        """One completion, or an async iterator of parsed SSE chunks when ``stream`` is true."""
        if not isinstance(payload, dict):
            raise TypeError("payload must be a JSON object")
        body = {**payload, "stream": stream}
        if stream:
            return self._stream(body)
        result = await self._request_json(
            "POST", "/internal/v1/chat/completions", body
        )
        if not isinstance(result.get("choices"), list):
            raise self._invalid_response()
        return result

    async def notify(
        self,
        *,
        title: str,
        body: str,
        kind: str = "info",
        source_id: str | None = None,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Submit one plain-text notice; the key makes a retry the same notice, not a second one."""
        if not title.strip() or not body.strip() or not idempotency_key.strip():
            raise ValueError("title, body and idempotency_key must be non-empty")
        payload = {"title": title, "body": body, "kind": kind, "source_id": source_id}
        return await self._request_json(
            "POST",
            "/internal/v1/notifications",
            payload,
            headers={"Idempotency-Key": idempotency_key},
        )

    async def _request_json(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        try:
            async with self._client() as client:
                async with client.stream(
                    method,
                    self._url(path),
                    json=body,
                    headers={**self._headers(), **(headers or {})},
                ) as response:
                    if not 200 <= response.status_code < 300:
                        raise await self._error(response)
                    raw = await self._bounded(response, MAX_RESPONSE_BYTES)
        except CoreError:
            raise
        except httpx.HTTPError:
            raise self._unavailable() from None
        return self._object(raw)

    async def _stream(
        self, body: dict[str, Any]
    ) -> AsyncIterator[dict[str, Any]]:
        try:
            async with self._client() as client:
                async with client.stream(
                    "POST",
                    self._url("/internal/v1/chat/completions"),
                    json=body,
                    headers=self._headers(stream=True),
                ) as response:
                    if not 200 <= response.status_code < 300:
                        raise await self._error(response)
                    data_lines: list[str] = []
                    total = 0
                    async for line in response.aiter_lines(MAX_EVENT_BYTES):
                        total += len(line.encode("utf-8")) + 1
                        if total > MAX_RESPONSE_BYTES:
                            raise self._too_large()
                        if line == "":
                            if data_lines:
                                event = "\n".join(data_lines)
                                data_lines.clear()
                                chunk = self._chunk(event)
                                if chunk is None:
                                    return
                                yield chunk
                            continue
                        if line.startswith(":"):
                            continue
                        field, _, value = line.partition(":")
                        if field != "data":
                            continue
                        data_lines.append(value[1:] if value.startswith(" ") else value)
                    if data_lines:
                        chunk = self._chunk("\n".join(data_lines))
                        if chunk is not None:
                            yield chunk
        except CoreError:
            raise
        except httpx.HTTPError:
            raise self._unavailable() from None

    async def _bounded(self, response: httpx.Response, limit: int) -> bytes:
        chunks: list[bytes] = []
        size = 0
        async for chunk in response.aiter_bytes():
            size += len(chunk)
            if size > limit:
                raise self._too_large()
            chunks.append(chunk)
        return b"".join(chunks)

    def _object(self, raw: bytes) -> dict[str, Any]:
        try:
            value = json.loads(raw)
        except (UnicodeDecodeError, ValueError):
            raise self._invalid_response() from None
        if not isinstance(value, dict):
            raise self._invalid_response()
        return value

    def _chunk(self, data: str) -> dict[str, Any] | None:
        if data == "[DONE]":
            return None
        if len(data.encode("utf-8")) > MAX_EVENT_BYTES:
            raise self._too_large()
        try:
            value = json.loads(data)
        except ValueError:
            raise self._invalid_response() from None
        if not isinstance(value, dict):
            raise self._invalid_response()
        error = value.get("error")
        if isinstance(error, dict):
            code = error.get("code")
            message = error.get("message")
            raise CoreError(
                502,
                code if isinstance(code, str) and _SAFE_CODE.fullmatch(code) else "STREAM_ERROR",
                _clean_message(message) if isinstance(message, str) else "Core stream failed",
            )
        if not isinstance(value.get("choices"), list):
            raise self._invalid_response()
        return value

    async def _error(self, response: httpx.Response) -> CoreError:
        status = response.status_code
        code = "HTTP_ERROR"
        message = _DEFAULT_MESSAGES.get(status, "Core request failed")
        raw = bytearray()
        async for chunk in response.aiter_bytes():
            remaining = MAX_ERROR_BYTES - len(raw)
            if remaining <= 0:
                break
            raw.extend(chunk[:remaining])
        try:
            value = json.loads(bytes(raw))
        except (UnicodeDecodeError, ValueError):
            value = None
        if isinstance(value, dict):
            detail = value.get("detail")
            if isinstance(detail, dict):
                candidate = detail.get("code")
                if isinstance(candidate, str) and _SAFE_CODE.fullmatch(candidate):
                    code = candidate
                candidate = detail.get("message")
                if isinstance(candidate, str):
                    message = _clean_message(candidate)
            elif isinstance(detail, str):
                message = _clean_message(detail)
        return CoreError(status, code, message)

    def _invalid_response(self) -> CoreError:
        return CoreError(200, "INVALID_RESPONSE", "Core returned an invalid response")

    def _too_large(self) -> CoreError:
        return CoreError(200, "RESPONSE_TOO_LARGE", "Core returned an oversized response")

    def _unavailable(self) -> CoreError:
        return CoreError(502, "CORE_UNAVAILABLE", "Core is unavailable")
