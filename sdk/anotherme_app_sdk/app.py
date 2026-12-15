"""The FastAPI shell shared by every AnotherMe application.

It owns the health contract Core reads, the inbound credential gate (Core's proxy header for the
app's own UI/API, the service bearer for ``/internal`` and ``/mcp``), the sanitized error surface,
and an optional MCP mount. Browser CORS is deliberately absent: an app is served same-origin
through Core's authenticated proxy.
"""

from __future__ import annotations

import hmac
import logging
import re
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import APIRouter, FastAPI, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.routing import get_route_path
from starlette.types import ASGIApp, Receive, Scope, Send

from .config import Config

if TYPE_CHECKING:
    from mcp.server.fastmcp import FastMCP

    from .db import AppDatabase

Lifespan = Callable[[FastAPI], AbstractAsyncContextManager[None]]

DEFAULT_STATIC_DIR = Path("/app/static")

#: A miss below these prefixes is a JSON 404, never a static file or the app shell.
_RESERVED_PREFIXES = ("internal", "mcp", "health")
_ALL_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"]
_NO_STORE = {"Cache-Control": "no-store"}
_UNAUTHORIZED_DETAIL = {
    "code": "UNAUTHENTICATED",
    "message": "A valid application credential is required",
}
_SAFE_ERROR_KEYS = frozenset({"input", "url"})
_BEARER = re.compile(rb"\ABearer ([^\s]+)\Z", re.IGNORECASE)
#: Core's reverse proxy adds this after stripping any browser-supplied copy.
_CORE_TOKEN_HEADER = b"x-anotherme-core-token"

logger = logging.getLogger(__name__)


class _InternalTokenMiddleware:
    """Authorize the same path Starlette routes, rejecting ambiguous paths outright.

    Two credentials exist, and which path accepts which is the point:

    * ``/internal`` and ``/mcp`` are Core-to-app calls. Only
      ``Authorization: Bearer <ANOTHERME_PROXY_TOKEN>`` is accepted, because the browser
      reaches those same paths through Core's proxy and must never be able to call them.
    * Every other path is the app's own UI/API. It accepts the Core proxy's
      ``X-AnotherMe-Core-Token`` header (added by Core, stripped from anything the browser
      sent) or the same bearer, so a sibling app on the shared network cannot read it.

    ``/health`` stays open: Core's and Docker's probes have no credential.
    ``root_path`` is stripped exactly once (the router's own rule) so a prefixed request cannot
    reach an ``/internal`` route unchecked. Non-canonical paths are refused rather than
    normalized, because the token gate and the static mount must agree on one path.
    """

    def __init__(self, app: ASGIApp, *, token: str) -> None:
        self.app = app
        self._expected = token.encode("utf-8")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return
        path = _canonical_route_path(scope)
        if path is None:
            await _refuse(scope, receive, send, status_code=status.HTTP_404_NOT_FOUND)
            return
        if not _is_health(path):
            provided = _bearer(scope)
            accepted = provided is not None and hmac.compare_digest(provided, self._expected)
            if not accepted and not _is_service_only(path):
                core_token = _single_header(scope, _CORE_TOKEN_HEADER)
                accepted = core_token is not None and hmac.compare_digest(
                    core_token, self._expected
                )
            if not accepted:
                await _refuse(scope, receive, send, status_code=status.HTTP_401_UNAUTHORIZED)
                return
        await self.app(scope, receive, send)


def _canonical_route_path(scope: Scope) -> str | None:
    """The root-stripped path only if it is unambiguous; ``None`` fails closed."""
    path = get_route_path(scope)
    if not path:
        # The request target is exactly root_path: the router sees the application root.
        return "/"
    if not path.startswith("/"):
        path = "/" + path
    if any(
        ord(character) < 0x20 or ord(character) == 0x7F or character == "\\"
        for character in path
    ):
        return None
    trailing_slash = path.endswith("/")
    segments = path.split("/")[1:]
    if segments and segments[-1] == "":
        segments = segments[:-1]
    if any(segment in {"", ".", ".."} for segment in segments):
        return None
    return "/" + "/".join(segments) + ("/" if trailing_slash and segments else "")


def _is_health(path: str) -> bool:
    return path == "/health" or path.startswith("/health/")


def _is_service_only(path: str) -> bool:
    """Paths Core calls directly, which the browser must not reach through the proxy."""
    return any(
        path == prefix or path.startswith(prefix + "/")
        for prefix in ("/internal", "/mcp")
    )


async def _refuse(
    scope: Scope, receive: Receive, send: Send, *, status_code: int
) -> None:
    if scope["type"] == "websocket":
        await send({"type": "websocket.close", "code": 1008})
        return
    response = _unauthorized() if status_code == 401 else _reserved_miss()
    await response(scope, receive, send)


def _bearer(scope: Scope) -> bytes | None:
    values = [
        value for name, value in scope.get("headers", ()) if name.lower() == b"authorization"
    ]
    if len(values) != 1:
        return None
    match = _BEARER.fullmatch(values[0])
    return match.group(1) if match is not None else None


def _single_header(scope: Scope, wanted: bytes) -> bytes | None:
    """One exact header value, or None when it is absent or repeated ambiguously."""
    values = [value for name, value in scope.get("headers", ()) if name.lower() == wanted]
    return values[0] if len(values) == 1 else None


def _unauthorized() -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_401_UNAUTHORIZED,
        content={"detail": _UNAUTHORIZED_DETAIL},
        headers={**_NO_STORE, "WWW-Authenticate": "Bearer"},
    )


def _validation_error_handler(
    _request: Request, exc: RequestValidationError
) -> JSONResponse:
    """Answer 422 without quoting the submitted value."""
    detail = [
        {key: value for key, value in error.items() if key not in _SAFE_ERROR_KEYS}
        for error in exc.errors()
    ]
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        content={"detail": jsonable_encoder(detail)},
    )


def _server_error_handler(_request: Request, _exc: Exception) -> JSONResponse:
    # The type only: an exception message may carry user text and this log is the server's.
    logger.error("unhandled error in application: %s", type(_exc).__name__)
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"detail": "Internal server error"},
    )


def _reserved_miss() -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_404_NOT_FOUND,
        content={"detail": "Not Found"},
        headers=_NO_STORE,
    )


def create_app(
    name: str,
    *,
    routes: Sequence[APIRouter] = (),
    mcp_factory: Callable[[], FastMCP] | None = None,
    lifespan: Lifespan | None = None,
    static_dir: str | Path | None = None,
    db: AppDatabase | None = None,
    config: Config | None = None,
) -> FastAPI:
    config = config if config is not None else Config.from_env()
    mcp = mcp_factory() if mcp_factory is not None else None

    @asynccontextmanager
    async def application_lifespan(app: FastAPI) -> AsyncIterator[None]:
        try:
            async with AsyncExitStack() as stack:
                if lifespan is not None:
                    await stack.enter_async_context(lifespan(app))
                if mcp is not None:
                    # A mounted Starlette sub-app's lifespan does not run; the session manager
                    # that serves /mcp must be started by this application's lifespan.
                    await stack.enter_async_context(mcp.session_manager.run())
                yield
        finally:
            if db is not None:
                await db.close()

    app = FastAPI(title=name, lifespan=application_lifespan)
    # FastAPI 0.165 deprecates the constructor argument; the attribute is what URL generation reads.
    app.root_path = config.root_path
    app.state.config = config
    app.state.db = db
    app.state.mcp = mcp
    app.add_exception_handler(RequestValidationError, _validation_error_handler)
    app.add_exception_handler(Exception, _server_error_handler)
    app.add_middleware(_InternalTokenMiddleware, token=config.proxy_token)

    @app.get("/health/live", include_in_schema=False)
    async def live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready", include_in_schema=False)
    async def ready() -> JSONResponse:
        migrations: list[str] = []
        if db is not None:
            try:
                migrations = await db.applied_versions()
            except Exception:
                # A probe reports "not ready"; it never surfaces the database error.
                return JSONResponse(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    content={"status": "unavailable"},
                )
        return JSONResponse({"status": "ok", "migrations": migrations})

    for route in routes:
        app.include_router(route)

    if mcp is not None:
        from .mcp import mount_mcp

        mount_mcp(app, mcp)

    directory = Path(static_dir) if static_dir is not None else DEFAULT_STATIC_DIR
    if directory.is_dir():
        # Registered before the catch-all mount, so a real route always wins; the guards keep
        # reserved prefixes from falling through to a file or the shell.
        for prefix in _RESERVED_PREFIXES:
            for pattern in (f"/{prefix}", f"/{prefix}/{{rest:path}}"):
                app.add_api_route(
                    pattern,
                    _reserved_miss,
                    methods=_ALL_METHODS,
                    include_in_schema=False,
                )
        app.mount("/", StaticFiles(directory=str(directory), html=True), name="static")

    return app
