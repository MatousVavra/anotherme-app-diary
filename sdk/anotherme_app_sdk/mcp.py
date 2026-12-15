"""MCP helper: one stateless Streamable HTTP FastMCP server mounted at a fixed path."""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from typing import Any, Callable, TypeVar
from uuid import UUID
from weakref import WeakKeyDictionary

from fastapi import FastAPI
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ValidationError

MAX_NAME_LENGTH = 128
MAX_PATH_LENGTH = 128
_PATH = re.compile(r"\A(?:/[A-Za-z0-9._~-]+)+\Z")

Function = TypeVar("Function", bound=Callable[..., Any])

_registered: "WeakKeyDictionary[FastMCP, set[str]]" = WeakKeyDictionary()


def create_mcp(name: str, *, instructions: str | None = None) -> FastMCP:
    """A FastMCP server that keeps no per-connection session state."""
    if not isinstance(name, str) or not name.strip() or len(name) > MAX_NAME_LENGTH:
        raise ValueError(f"name must be 1..{MAX_NAME_LENGTH} characters")
    if instructions is not None and not isinstance(instructions, str):
        raise TypeError("instructions must be text")
    return FastMCP(name, instructions=instructions, stateless_http=True)


def mount_mcp(app: FastAPI, mcp: FastMCP, path: str = "/mcp") -> None:
    """Mount the official Streamable HTTP ASGI app at one safe, literal path.

    The mounted sub-app's lifespan does not run under a mount; ``create_app`` starts
    ``mcp.session_manager`` in the application lifespan.
    """
    if (
        not isinstance(path, str)
        or len(path) > MAX_PATH_LENGTH
        or _PATH.fullmatch(path) is None
    ):
        raise ValueError("MCP path must be a literal absolute path without wildcards")
    mcp.settings.streamable_http_path = "/"
    app.mount(path, mcp.streamable_http_app())


def tool(mcp: FastMCP, *, read_only: bool = False) -> Callable[[Function], Function]:
    """Register a tool with the annotation Core's approval policy reads."""
    if not isinstance(read_only, bool):
        raise TypeError("read_only must be a boolean")

    def decorator(function: Function) -> Function:
        names = _registered.setdefault(mcp, set())
        name = function.__name__
        if name in names:
            raise ValueError(f"duplicate MCP tool name: {name}")
        mcp.tool(annotations=ToolAnnotations(readOnlyHint=read_only))(function)
        names.add(name)
        return function

    return decorator


def _encode(value: object) -> object:
    """JSON-safe form of the values a tool result carries."""
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")  # type: ignore[union-attr]
    raise TypeError(f"cannot serialize {type(value).__name__}")


def dump_json(value: object) -> str:
    """One JSON answer for a tool result; models use their own JSON mode."""
    if hasattr(value, "model_dump_json"):
        return value.model_dump_json()  # type: ignore[union-attr]
    return json.dumps(value, default=_encode, ensure_ascii=False)


def validate_model(model: type[BaseModel], value: Any) -> Any:
    """Pydantic validation inside a tool: Core's bounded schema validator refuses ``$ref``.

    The submitted value is never echoed: the message names only the model.
    """
    try:
        return model.model_validate(value)
    except ValidationError:
        raise ValueError(f"Invalid {model.__name__} arguments") from None
