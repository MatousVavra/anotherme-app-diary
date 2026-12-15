"""The Diary's outbound Core boundary.

Two capabilities only: model completions through the SDK's ``CoreClient`` (extraction)
and restricted app-origin chat runs at ``/internal/v1/chat/runs`` (the explicit handoff).
The app gateway token is sent as a bearer header and is never logged or returned.
"""

from __future__ import annotations

from typing import Any, Callable

import httpx2
from anotherme_app_sdk import Config


class HandoffError(Exception):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code


class DiaryCore:
    def __init__(
        self,
        config: Config,
        *,
        client_factory: Callable[..., httpx2.AsyncClient] = httpx2.AsyncClient,
    ) -> None:
        self.config = config
        self._client_factory = client_factory

    def _client(self, *, timeout: httpx2.Timeout | None = None) -> httpx2.AsyncClient:
        return self._client_factory(
            base_url=self.config.core_url,
            timeout=timeout or httpx2.Timeout(30.0),
            follow_redirects=False,
        )

    async def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        timeout: httpx2.Timeout | None = None,
    ) -> dict[str, Any]:
        async with self._client(timeout=timeout) as client:
            response = await client.request(
                method,
                path,
                headers={"Authorization": f"Bearer {self.config.app_token}"},
                json=body,
            )
        if response.status_code >= 400:
            raise HandoffError(
                "CORE_UNAVAILABLE", "Core refused or could not run the request"
            )
        try:
            payload = response.json()
        except ValueError:
            raise HandoffError(
                "INVALID_RESPONSE", "Core returned an unusable answer"
            ) from None
        return payload if isinstance(payload, dict) else {}

    async def run_chat(
        self,
        *,
        prompt: str,
        idempotency_key: str,
        source: str,
        allowed_tools: list[dict[str, str]],
    ) -> dict[str, Any]:
        return await self._request(
            "POST",
            "/internal/v1/chat/runs",
            {
                "prompt": prompt,
                "idempotency_key": idempotency_key,
                "source": source,
                "allowed_tools": allowed_tools,
            },
            # Core drives the complete run (model rounds included) before it answers.
            timeout=httpx2.Timeout(30.0, read=600.0),
        )

    async def get_run(self, run_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/internal/v1/chat/runs/{run_id}")

    async def transcribe_audio(
        self,
        *,
        filename: str,
        content: bytes,
        content_type: str,
        model: str,
    ) -> dict[str, Any]:
        """Upload one recording to Core's transcription gateway; the engine and key stay there."""
        # A long recording (or a slow CPU whisper behind Core) outlives the ordinary 30 s read;
        # giving up early would mark the entry failed while Core may still finish and charge it.
        async with self._client(timeout=httpx2.Timeout(30.0, read=300.0)) as client:
            response = await client.post(
                "/internal/v1/audio/transcriptions",
                headers={"Authorization": f"Bearer {self.config.app_token}"},
                files={"file": (filename, content, content_type)},
                data={"model": model},
            )
        if response.status_code >= 400:
            raise HandoffError(
                "TRANSCRIPTION_REFUSED", "Core refused or could not run the transcription"
            )
        try:
            payload = response.json()
        except ValueError:
            raise HandoffError("INVALID_RESPONSE", "Core returned an unusable answer") from None
        return payload if isinstance(payload, dict) else {}
