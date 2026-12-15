"""Bounded audio ingestion.

The stored name is derived from the content hash, a random id and a sniffed MIME type,
never from the uploaded filename, so a hostile name cannot choose a path and two entries
never share one file. Only real audio headers are accepted; an extension is not evidence.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from fastapi import UploadFile

MAX_AUDIO_BYTES = 100 * 1024 * 1024
_CHUNK = 1024 * 1024

#: mime -> (extension, predicate over the first bytes)
ALLOWED_AUDIO: dict[str, tuple[str, object]] = {
    "audio/wav": ("wav", lambda head: head[:4] == b"RIFF" and head[8:12] == b"WAVE"),
    "audio/mpeg": (
        "mp3",
        lambda head: head[:3] == b"ID3"
        or head[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"),
    ),
    "audio/ogg": ("ogg", lambda head: head[:4] == b"OggS"),
    "audio/webm": ("webm", lambda head: head[:4] == b"\x1aE\xdf\xa3"),
    "audio/mp4": ("m4a", lambda head: head[4:8] == b"ftyp"),
}


class AudioError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class StoredAudio:
    name: str
    mime: str
    bytes: int
    sha256: str


def sniff_mime(head: bytes) -> str | None:
    for mime, (_extension, predicate) in ALLOWED_AUDIO.items():
        if predicate(head):  # type: ignore[operator]
            return mime
    return None


async def store_upload(
    upload: UploadFile, directory: Path, *, max_bytes: int = MAX_AUDIO_BYTES
) -> StoredAudio:
    directory.mkdir(parents=True, exist_ok=True)
    temporary = directory / f".upload-{uuid4().hex}.tmp"
    hasher = hashlib.sha256()
    size = 0
    head = b""
    try:
        with temporary.open("wb") as handle:
            while chunk := await upload.read(_CHUNK):
                size += len(chunk)
                if size > max_bytes:
                    raise AudioError(
                        "AUDIO_TOO_LARGE",
                        f"The audio upload exceeds {max_bytes // (1024 * 1024)} MiB",
                    )
                if len(head) < 16:
                    head += chunk[: 16 - len(head)]
                hasher.update(chunk)
                handle.write(chunk)
        if size == 0:
            raise AudioError("AUDIO_EMPTY", "The audio upload is empty")
        mime = sniff_mime(head)
        if mime is None:
            raise AudioError(
                "AUDIO_UNSUPPORTED", "Only real WAV, MP3, OGG, WebM or M4A audio is accepted"
            )
        digest = hasher.hexdigest()
        # One file per upload: a shared content-hash name would let deleting one entry's audio
        # remove another entry's identical recording.
        name = f"{digest}-{uuid4().hex}.{ALLOWED_AUDIO[mime][0]}"
        temporary.replace(directory / name)
        return StoredAudio(name=name, mime=mime, bytes=size, sha256=digest)
    finally:
        temporary.unlink(missing_ok=True)
