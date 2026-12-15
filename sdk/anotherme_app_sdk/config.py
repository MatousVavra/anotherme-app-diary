"""The ANOTHERME_* environment contract an application container receives.

Only application identity, transport and storage settings are read. Provider credentials belong
to Core and are never part of this process's configuration; error messages name the variable but
never quote its value.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

APP_ID_MAX_LENGTH = 253
TOKEN_MAX_LENGTH = 4096

#: The same reverse-DNS shape Core and the Installer validate.
_APP_ID = re.compile(
    r"\A[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+\Z"
)
_TOKEN = re.compile(r"\A[\x21-\x7e]+\Z")
_ROOT_SEGMENT = re.compile(r"\A[A-Za-z0-9._~-]+\Z")


class ConfigError(ValueError):
    """A required ANOTHERME_* setting is missing or invalid."""


@dataclass(frozen=True)
class Config:
    app_id: str
    core_url: str
    app_token: str = field(repr=False)
    proxy_token: str = field(repr=False)
    root_path: str
    data_dir: Path

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            app_id=_app_id(os.environ.get("ANOTHERME_APP_ID")),
            core_url=_core_url(os.environ.get("ANOTHERME_CORE_URL")),
            app_token=_token("ANOTHERME_APP_TOKEN", os.environ.get("ANOTHERME_APP_TOKEN")),
            proxy_token=_token(
                "ANOTHERME_PROXY_TOKEN", os.environ.get("ANOTHERME_PROXY_TOKEN")
            ),
            root_path=_root_path(os.environ.get("ANOTHERME_ROOT_PATH")),
            data_dir=_data_dir(os.environ.get("ANOTHERME_DATA_DIR", "/data")),
        )


def _invalid(name: str) -> ConfigError:
    return ConfigError(f"{name} is invalid")


def _app_id(value: str | None) -> str:
    if (
        not value
        or len(value) > APP_ID_MAX_LENGTH
        or _APP_ID.fullmatch(value) is None
    ):
        raise _invalid("ANOTHERME_APP_ID")
    return value


def _core_url(value: str | None) -> str:
    if not value or any(ord(character) <= 0x20 or ord(character) == 0x7F for character in value):
        raise _invalid("ANOTHERME_CORE_URL")
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise _invalid("ANOTHERME_CORE_URL") from None
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
        or (port is not None and not 0 < port <= 65535)
    ):
        raise _invalid("ANOTHERME_CORE_URL")
    return value.rstrip("/")


def _token(name: str, value: str | None) -> str:
    if (
        not value
        or len(value) > TOKEN_MAX_LENGTH
        or _TOKEN.fullmatch(value) is None
    ):
        raise _invalid(name)
    return value


def _root_path(value: str | None) -> str:
    if (
        not value
        or not value.startswith("/")
        or not value.endswith("/")
        or any(
            ord(character) <= 0x20 or ord(character) == 0x7F
            for character in value
        )
        or "\\" in value
        or "?" in value
        or "#" in value
    ):
        raise _invalid("ANOTHERME_ROOT_PATH")
    for segment in value.strip("/").split("/") if value != "/" else ():
        if segment in {".", ".."} or _ROOT_SEGMENT.fullmatch(segment) is None:
            raise _invalid("ANOTHERME_ROOT_PATH")
    return value


def _data_dir(value: str) -> Path:
    if (
        not value
        or not os.path.isabs(value)
        or any(ord(character) < 0x20 or ord(character) == 0x7F for character in value)
    ):
        raise _invalid("ANOTHERME_DATA_DIR")
    return Path(value)
