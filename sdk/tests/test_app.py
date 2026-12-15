"""create_app: health, header-only proxy-token gate, sanitized errors, static never shadowing."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

import httpx2 as httpx
import pytest
from fastapi import APIRouter, FastAPI, WebSocket
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field
from starlette.websockets import WebSocketDisconnect

from anotherme_app_sdk import AppDatabase, Config, Migration, create_app, ui_config_router

APP_ID = "com.example.notes"
APP_TOKEN = "app-token-value"
PROXY_TOKEN = "proxy-token-value"
ROOT_PATH = "/apps/com.example.notes/"


def make_config(root_path: str = ROOT_PATH) -> Config:
    return Config(
        app_id=APP_ID,
        core_url="http://core:8000",
        app_token=APP_TOKEN,
        proxy_token=PROXY_TOKEN,
        root_path=root_path,
        data_dir=Path("/data"),
    )


def asgi_client(
    app: FastAPI, root_path: str = "", *, core_token: bool = True
) -> httpx.AsyncClient:
    """A client shaped like Core's proxy: the Core token header is present unless asked otherwise."""
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=app, raise_app_exceptions=False, root_path=root_path
        ),
        base_url="http://test",
        headers={"x-anotherme-core-token": PROXY_TOKEN} if core_token else {},
    )


async def raw_get(
    app: FastAPI,
    path: str,
    *,
    root_path: str = "",
    headers: tuple[tuple[str, str], ...] = (),
) -> tuple[int, dict[str, str], bytes]:
    """Send the exact path bytes a hostile peer could send, bypassing client normalization."""
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("latin-1"),
        "query_string": b"",
        "root_path": root_path,
        "headers": [
            (name.lower().encode("latin-1"), value.encode("latin-1"))
            for name, value in headers
        ],
        "server": ("test", 80),
        "client": ("test", 1),
    }
    sent: list[dict] = []
    requested = False
    disconnected = asyncio.Event()

    async def receive() -> dict:
        nonlocal requested
        if not requested:
            requested = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict) -> None:
        sent.append(message)

    await app(scope, receive, send)
    start = next(message for message in sent if message["type"] == "http.response.start")
    response_headers = {
        key.decode("latin-1").lower(): value.decode("latin-1")
        for key, value in start.get("headers", [])
    }
    body = b"".join(
        message.get("body", b"")
        for message in sent
        if message["type"] == "http.response.body"
    )
    return start["status"], response_headers, body


def internal_router() -> APIRouter:
    router = APIRouter()

    @router.get("/internal/ping")
    async def ping() -> dict[str, str]:
        return {"status": "pong"}

    return router


@pytest.mark.anyio
async def test_health_live_and_ready_without_a_database() -> None:
    app = create_app("Notes", config=make_config())

    async with asgi_client(app) as client:
        live = await client.get("/health/live")
        ready = await client.get("/health/ready")

    assert live.status_code == 200
    assert live.json() == {"status": "ok"}
    assert ready.status_code == 200
    assert ready.json() == {"status": "ok", "migrations": []}


@pytest.mark.anyio
async def test_ready_reports_applied_migration_versions(tmp_path: Path) -> None:
    db = AppDatabase(tmp_path / "app.db")
    await db.migrate(
        [
            Migration("0001_initial", "CREATE TABLE notes (id INTEGER PRIMARY KEY);"),
            Migration("0002_tags", "ALTER TABLE notes ADD COLUMN tag TEXT;"),
        ]
    )
    app = create_app("Notes", config=make_config(), db=db)

    async with app.router.lifespan_context(app):
        async with asgi_client(app) as client:
            ready = await client.get("/health/ready")

    assert ready.status_code == 200
    assert ready.json() == {
        "status": "ok",
        "migrations": ["0001_initial", "0002_tags"],
    }


@pytest.mark.anyio
async def test_ready_is_unavailable_when_the_database_cannot_open(tmp_path: Path) -> None:
    # A directory is a path SQLite cannot open as a database file.
    db = AppDatabase(tmp_path)
    app = create_app("Notes", config=make_config(), db=db)

    async with asgi_client(app) as client:
        ready = await client.get("/health/ready")
    # ASGITransport does not run the lifespan; close the pool this test opened explicitly.
    await db.close()

    assert ready.status_code == 503
    assert ready.json() == {"status": "unavailable"}
    assert "unable to open" not in ready.text.lower()


@pytest.mark.anyio
async def test_non_internal_surfaces_require_a_caller_credential() -> None:
    """The Core proxy's header (or the service bearer) is the only way in, as on /internal."""
    router = APIRouter()

    @router.get("/api/v1/ping")
    async def ping() -> dict[str, str]:
        return {"status": "pong"}

    app = create_app("Notes", config=make_config(), routes=(router,))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    ) as client:
        missing = await client.get("/api/v1/ping")
        wrong = await client.get("/api/v1/ping", headers={"x-anotherme-core-token": "wrong"})
        app_token = await client.get(
            "/api/v1/ping", headers={"x-anotherme-core-token": APP_TOKEN}
        )
        duplicated = await client.get(
            "/api/v1/ping",
            headers=[
                ("x-anotherme-core-token", PROXY_TOKEN),
                ("x-anotherme-core-token", PROXY_TOKEN),
            ],
        )
        browser = await client.get(
            "/api/v1/ping", headers={"x-anotherme-core-token": PROXY_TOKEN}
        )
        service = await client.get(
            "/api/v1/ping", headers={"authorization": f"Bearer {PROXY_TOKEN}"}
        )

    assert missing.status_code == 401
    assert wrong.status_code == 401
    assert app_token.status_code == 401
    assert duplicated.status_code == 401
    assert missing.text == wrong.text == app_token.text
    assert PROXY_TOKEN not in missing.text
    assert browser.status_code == 200
    assert browser.json() == {"status": "pong"}
    assert service.status_code == 200


@pytest.mark.anyio
async def test_internal_paths_require_the_exact_proxy_bearer() -> None:
    app = create_app("Notes", config=make_config(), routes=(internal_router(),))

    failures = [
        {},
        {"authorization": "Bearer wrong-token"},
        {"authorization": f"Bearer {APP_TOKEN}"},
        {"authorization": f"Bearer {PROXY_TOKEN} extra"},
        {"authorization": f"Basic {PROXY_TOKEN}"},
        {"authorization": "Bearer tökén".encode("latin-1")},
        [
            ("authorization", f"Bearer {PROXY_TOKEN}"),
            ("authorization", f"Bearer {PROXY_TOKEN}"),
        ],
    ]
    bodies = set()
    async with asgi_client(app) as client:
        for headers in failures:
            response = await client.get("/internal/ping", headers=headers)
            assert response.status_code == 401
            assert response.headers["cache-control"] == "no-store"
            bodies.add(response.text)
        query = await client.get("/internal/ping", params={"token": PROXY_TOKEN})
        assert query.status_code == 401
        bodies.add(query.text)

        accepted = await client.get(
            "/internal/ping", headers={"authorization": f"Bearer {PROXY_TOKEN}"}
        )
        lowercase = await client.get(
            "/internal/ping", headers={"authorization": f"bearer {PROXY_TOKEN}"}
        )

    assert len(bodies) == 1
    assert PROXY_TOKEN not in bodies.pop()
    assert accepted.status_code == 200
    assert accepted.json() == {"status": "pong"}
    assert lowercase.status_code == 200


@pytest.mark.anyio
@pytest.mark.parametrize(
    "path", ["/internal/ping", f"{ROOT_PATH}/internal/ping"]
)
async def test_internal_gate_follows_the_router_path_with_root_path(path: str) -> None:
    """The gate must authorize the path Starlette serves, prefixed or already stripped."""
    app = create_app("Notes", config=make_config(), routes=(internal_router(),))

    async with asgi_client(app, root_path=ROOT_PATH) as client:
        missing = await client.get(path)
        wrong = await client.get(path, headers={"authorization": "Bearer wrong"})
        non_ascii = await client.get(
            path, headers={"authorization": "Bearer tökén".encode("latin-1")}
        )
        accepted = await client.get(
            path, headers={"authorization": f"Bearer {PROXY_TOKEN}"}
        )

    assert missing.status_code == 401
    assert wrong.status_code == 401
    assert non_ascii.status_code == 401
    assert missing.text == wrong.text == non_ascii.text
    assert accepted.status_code == 200
    assert accepted.json() == {"status": "pong"}


@pytest.mark.anyio
async def test_gate_strips_root_path_once_and_refuses_traversal() -> None:
    app = create_app("Notes", config=make_config(), routes=(internal_router(),))

    # Both the prefixed and the already-stripped path reach the same internal route.
    for path in (f"{ROOT_PATH}/internal/ping", "/internal/ping"):
        status, _, _ = await raw_get(app, path, root_path=ROOT_PATH)
        assert status == 401, path

    # A root-relative climb must not be normalized into an authorized internal path.
    status, _, body = await raw_get(
        app,
        f"{ROOT_PATH}/../internal/ping",
        root_path=ROOT_PATH,
    )
    assert status == 404
    assert b"pong" not in body


@pytest.mark.anyio
async def test_prefixed_app_root_reaches_the_root_route() -> None:
    router = APIRouter()

    @router.get("/")
    async def root() -> dict[str, str]:
        return {"page": "root"}

    app = create_app("Notes", config=make_config(), routes=(router,))

    async with asgi_client(app, root_path=ROOT_PATH) as client:
        prefixed = await client.get(f"{ROOT_PATH}/")
        unprefixed = await client.get("/")

    assert prefixed.status_code == 200
    assert prefixed.json() == {"page": "root"}
    assert unprefixed.status_code == 200


def test_internal_websocket_requires_the_bearer() -> None:
    router = APIRouter()

    @router.websocket("/internal/socket")
    async def socket(websocket: WebSocket) -> None:
        await websocket.accept()
        await websocket.send_text("open")
        await websocket.close()

    app = create_app("Notes", config=make_config(), routes=(router,))

    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect) as info:
            with client.websocket_connect("/internal/socket"):
                pass
        assert info.value.code == 1008
        with client.websocket_connect(
            "/internal/socket", headers={"authorization": f"Bearer {PROXY_TOKEN}"}
        ) as websocket:
            assert websocket.receive_text() == "open"


@pytest.mark.anyio
async def test_health_endpoints_are_not_token_gated() -> None:
    app = create_app("Notes", config=make_config())

    async with asgi_client(app) as client:
        assert (await client.get("/health/live")).status_code == 200
        assert (await client.get("/health/ready")).status_code == 200


@pytest.mark.anyio
async def test_cors_is_absent_by_default() -> None:
    app = create_app("Notes", config=make_config(), routes=(internal_router(),))

    async with asgi_client(app) as client:
        response = await client.get(
            "/health/live", headers={"origin": "http://evil.invalid"}
        )
        preflight = await client.options(
            "/internal/ping",
            headers={
                "origin": "http://evil.invalid",
                "access-control-request-method": "GET",
            },
        )

    assert "access-control-allow-origin" not in response.headers
    assert "access-control-allow-origin" not in preflight.headers


@pytest.mark.anyio
async def test_unhandled_exception_is_sanitized() -> None:
    router = APIRouter()

    @router.get("/boom")
    async def boom() -> None:
        raise RuntimeError("super-secret-traceback")

    app = create_app("Notes", config=make_config(), routes=(router,))

    async with asgi_client(app) as client:
        response = await client.get("/boom")

    assert response.status_code == 500
    assert response.json() == {"detail": "Internal server error"}
    assert "super-secret-traceback" not in response.text
    assert "RuntimeError" not in response.text


@pytest.mark.anyio
async def test_unhandled_exception_is_logged_by_type_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    router = APIRouter()

    @router.get("/boom")
    async def boom() -> None:
        raise RuntimeError("super-secret-traceback")

    app = create_app("Notes", config=make_config(), routes=(router,))

    with caplog.at_level(logging.ERROR):
        async with asgi_client(app) as client:
            response = await client.get("/boom")

    assert response.status_code == 500
    assert any("RuntimeError" in record.getMessage() for record in caplog.records)
    assert "super-secret-traceback" not in caplog.text


@pytest.mark.anyio
async def test_validation_errors_do_not_echo_the_submitted_value() -> None:
    class Item(BaseModel):
        name: str = Field(min_length=10)

    router = APIRouter()

    @router.post("/items")
    async def create(item: Item) -> Item:
        return item

    app = create_app("Notes", config=make_config(), routes=(router,))
    submitted = "SHORT-SECRET"

    async with asgi_client(app) as client:
        response = await client.post("/items", json={"name": submitted})

    assert response.status_code == 422
    assert submitted not in response.text
    detail = response.json()["detail"]
    assert detail and {"loc", "type", "msg"} <= set(detail[0])


@pytest.mark.anyio
async def test_static_files_never_shadow_reserved_prefixes_or_routes(
    tmp_path: Path,
) -> None:
    static = tmp_path / "static"
    (static / "internal").mkdir(parents=True)
    (static / "mcp").mkdir()
    (static / "health").mkdir()
    (static / "api" / "v1").mkdir(parents=True)
    (static / "index.html").write_text("<html>shell</html>", encoding="utf-8")
    (static / "asset.js").write_text("console.log('asset')", encoding="utf-8")
    (static / "internal" / "hidden.txt").write_text("internal", encoding="utf-8")
    (static / "mcp" / "hidden.txt").write_text("mcp", encoding="utf-8")
    (static / "health" / "hidden.txt").write_text("health", encoding="utf-8")
    (static / "api" / "v1" / "ping").write_text("static-api", encoding="utf-8")

    router = APIRouter()

    @router.get("/api/v1/ping")
    async def api_ping() -> dict[str, str]:
        return {"route": "api"}

    app = create_app(
        "Notes",
        config=make_config(),
        routes=(internal_router(), router),
        static_dir=static,
    )
    auth = {"authorization": f"Bearer {PROXY_TOKEN}"}

    async with asgi_client(app) as client:
        assert (await client.get("/")).text == "<html>shell</html>"
        assert (await client.get("/asset.js")).text == "console.log('asset')"
        assert (await client.get("/api/v1/ping")).json() == {"route": "api"}
        assert (await client.get("/internal/ping", headers=auth)).status_code == 200
        assert (await client.get("/internal/hidden.txt", headers=auth)).status_code == 404
        assert (await client.get("/internal/hidden.txt")).status_code == 401
        assert (await client.get("/mcp/hidden.txt")).status_code == 401
        assert (await client.get("/mcp/hidden.txt", headers=auth)).status_code == 404
        assert (await client.get("/health/hidden.txt")).status_code == 404


@pytest.mark.anyio
async def test_non_canonical_paths_and_bare_prefixes_never_reach_static(
    tmp_path: Path,
) -> None:
    static = tmp_path / "static"
    for prefix in ("internal", "mcp", "health"):
        (static / prefix).mkdir(parents=True)
        (static / prefix / "index.html").write_text(f"{prefix}-index", encoding="utf-8")
    (static / "internal" / "hidden.txt").write_text("internal-secret", encoding="utf-8")
    (static / "asset.js").write_text("asset", encoding="utf-8")

    app = create_app(
        "Notes",
        config=make_config(),
        routes=(internal_router(),),
        static_dir=static,
    )
    auth = (("authorization", f"Bearer {PROXY_TOKEN}"),)

    for path in (
        "//internal/hidden.txt",
        "/x/../internal/hidden.txt",
        "/./internal/hidden.txt",
        "/internal/../internal/hidden.txt",
    ):
        status, _, body = await raw_get(app, path)
        assert status == 404, path
        assert b"internal-secret" not in body, path

    # The bare prefixes have no static fallback either, even with a valid bearer.
    for prefix in ("internal", "mcp", "health"):
        status, _, body = await raw_get(app, f"/{prefix}", headers=auth)
        assert status == 404, prefix
        assert f"{prefix}-index".encode() not in body, prefix

    # An ordinary static file is still served, for the proxy that carries the Core token.
    status, _, body = await raw_get(
        app, "/asset.js", headers=(("x-anotherme-core-token", PROXY_TOKEN),)
    )
    assert status == 200
    assert body == b"asset"


@pytest.mark.anyio
async def test_root_path_comes_from_config() -> None:
    app = create_app("Notes", config=make_config())

    assert app.root_path == ROOT_PATH


@pytest.mark.anyio
async def test_lifespan_composes_user_lifespan_and_closes_the_database(
    tmp_path: Path,
) -> None:
    events: list[str] = []
    db = AppDatabase(tmp_path / "app.db")

    async def close() -> None:
        events.append("db closed")

    db.close = close  # type: ignore[method-assign]

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        events.append("user enter")
        yield
        events.append("user exit")

    app = create_app("Notes", config=make_config(), lifespan=lifespan, db=db)

    async with app.router.lifespan_context(app):
        events.append("serving")

    assert events == ["user enter", "serving", "user exit", "db closed"]


@pytest.mark.anyio
async def test_supplied_state_is_available_on_the_application() -> None:
    config = make_config()
    db = AppDatabase(Path("/tmp/unused.db"))

    app = create_app("Notes", config=config, db=db)

    assert app.state.config is config
    assert app.state.db is db
    assert app.title == "Notes"
    await db.close()


def test_ui_config_router_reports_identity_prefix_and_views() -> None:
    app = FastAPI()
    app.include_router(ui_config_router(make_config(), ("list", "duplicates")))

    response = TestClient(app).get("/api/v1/ui/config")

    assert response.json() == {
        "app_id": APP_ID,
        "root_path": ROOT_PATH,
        "views": ["list", "duplicates"],
    }
