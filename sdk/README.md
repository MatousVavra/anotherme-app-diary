# AnotherMe App SDK

A small, standalone Python package for building AnotherMe applications. It wraps the HTTP/MCP
contract an app shares with Core; it never imports Core and never sees provider credentials.

Requires Python 3.12 or newer.

## What it provides

| Module | Purpose |
| --- | --- |
| `Config` | Reads and validates the `ANOTHERME_*` environment an app container receives. |
| `CoreClient` | Calls Core's internal OpenAI-compatible API with the app's gateway token. |
| `create_app` | FastAPI shell with health probes, the inbound credential gate, sanitized errors and optional MCP/static mounts. |
| `create_mcp`, `mount_mcp`, `tool` | Stateless FastMCP Streamable HTTP server at `/mcp`, with read-only/write annotations. |
| `AppDatabase` | App-owned SQLite (WAL, foreign keys, busy timeout) with parameterized access and additive migrations. |

## Environment

`Config.from_env()` reads exactly these variables and nothing else:

| Variable | Requirement |
| --- | --- |
| `ANOTHERME_APP_ID` | Lowercase reverse-DNS id, for example `com.example.notes`. |
| `ANOTHERME_CORE_URL` | `http`/`https` URL with a host, no credentials, query or fragment. |
| `ANOTHERME_APP_TOKEN` | Non-empty bounded token. Sent only on outbound Core calls. |
| `ANOTHERME_PROXY_TOKEN` | Non-empty bounded token. Required on inbound `/internal` calls. |
| `ANOTHERME_ROOT_PATH` | Absolute path beginning and ending with `/`, for example `/apps/com.example.notes/`. |
| `ANOTHERME_DATA_DIR` | Absolute data directory; defaults to `/data`. |

Provider keys such as `OPENAI_API_KEY` are never read, and configuration errors name only the
variable, never its value.

## A minimal app

```python
from contextlib import asynccontextmanager

from fastapi import APIRouter

from anotherme_app_sdk import (
    AppDatabase,
    Config,
    CoreClient,
    Migration,
    create_app,
)

config = Config.from_env()
db = AppDatabase(config.data_dir / "notes.db")
core = CoreClient(config)
router = APIRouter()


@router.get("/api/v1/models")
async def models():
    return await core.models()


@asynccontextmanager
async def lifespan(app):
    await db.migrate(
        [Migration("0001_initial", "CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT);")]
    )
    yield


app = create_app(
    "Notes",
    config=config,
    routes=(router,),
    db=db,
    lifespan=lifespan,
    static_dir="/app/static",
)
```

Run it with `uvicorn app:app --host 0.0.0.0 --port 8000`. When the deployment can, pass the same
prefix to the server as well (`--root-path /apps/com.example.notes/`); `create_app` records it on
the application from `ANOTHERME_ROOT_PATH`.

`create_app` always serves `GET /health/live` and `GET /health/ready`. Readiness answers
`{"status": "ok", "migrations": [...]}` only while the configured database answers; otherwise it is
`503 {"status": "unavailable"}` with no exception text. Core reads that migration list after install.

### Inbound authentication

Every path except `/health*` requires a credential:

- `/internal` and `/mcp` are Core-to-app calls. They accept only
  `Authorization: Bearer <ANOTHERME_PROXY_TOKEN>`. The browser reaches those same paths through
  Core's proxy, so accepting anything the browser can send would let a page call them.
- Every other path (the app's own UI and API) accepts either that bearer or Core's
  `X-AnotherMe-Core-Token` header. Core's reverse proxy adds that header and strips any
  browser-supplied copy, so a browser reaches the app through Core, while a sibling app on the
  shared Docker network reaches nothing.

The token is never accepted from a query parameter or body, and every missing, malformed,
non-ASCII or wrong value gets the same `401` with `Cache-Control: no-store`. Health endpoints are
not gated. The check follows the same `root_path`-stripped path Starlette routes (so a prefixed
request cannot slip past it), covers WebSocket scopes, and refuses non-canonical paths (`//`,
`.`/`..` segments, backslashes) with `404` instead of normalizing them.

The app's own `ANOTHERME_APP_TOKEN` is the distinct credential for calling Core and is never
accepted inbound.

### Behind Core's proxy

The browser never reaches an app directly: Core serves it at `/apps/<id>/` and forwards each
request with the app's `X-AnotherMe-Core-Token`. Three things do not cross that proxy, so an app
must not depend on them:

- **Cookies.** `Cookie` and `Set-Cookie` are stripped in both directions. Keep no browser session
  state; the proxy credential is the identity.
- **Redirects.** `Location` is removed, so answer with a body and a status instead of a 3xx.
- **WebSockets.** They are refused; use HTTP streaming (SSE) for a long answer.

The request carries `X-Forwarded-Prefix`, and the container is configured with
`ANOTHERME_ROOT_PATH`; build URLs from `root_path` (FastAPI does this for you) instead of the host
root.

## Calling Core

```python
models = await core.models()
answer = await core.chat_completions(
    {"model": "00000000-0000-0000-0000-000000000001", "messages": [{"role": "user", "content": "hi"}]}
)
stream = await core.chat_completions({...}, stream=True)
async for chunk in stream:
    ...
```

`CoreClient` uses a finite timeout, never follows redirects, sends only the app gateway token, caps
response sizes, and raises `CoreError(status, code, message)` built from Core's safe error detail.
Request bodies and tokens are never logged or quoted in errors. A stream should be closed if you
stop iterating early (`await stream.aclose()`).

## MCP tools

```python
from anotherme_app_sdk import create_app, create_mcp, tool

mcp = create_mcp("Notes")


@tool(mcp, read_only=True)
async def search(query: str) -> list[str]:
    return [...]


@tool(mcp)
async def create_note(body: str) -> str:
    return "created"


app = create_app("Notes", mcp_factory=lambda: mcp, config=config)
```

Tools are mounted at `/mcp`; Core calls `http://<app-alias>:8000/mcp/`. The mounted server is
stateless Streamable HTTP and its session manager runs in the application lifespan. Tool signatures
are validated by Pydantic through FastMCP, and `read_only` is exposed as the MCP `readOnlyHint`
annotation Core's approval policy reads. Duplicate tool names are refused at registration.

## SQLite migrations

```python
db = AppDatabase("/data/notes.db")
await db.execute("INSERT INTO notes (body) VALUES (?)", ("text",))
row = await db.fetch_one("SELECT * FROM notes WHERE id = ?", (1,))
rows = await db.fetch_all("SELECT * FROM notes")

async with db.transaction() as connection:
    await connection.execute("UPDATE notes SET body = ? WHERE id = ?", ("new", 1))

await db.migrate([Migration("0001_initial", "CREATE TABLE notes (id INTEGER PRIMARY KEY);")])
```

The connection is opened lazily with `journal_mode=WAL`, `foreign_keys=ON` and
`busy_timeout=5000`, each verified. Statements and transactions are serialized on one connection:
a transaction holds the connection for its task, `execute`/`fetch_*` from other tasks wait instead
of joining it, and concurrent `transaction()` calls queue rather than fail as nested. `migrate`
records applied versions in `app_schema_migrations`,
runs each migration plus its ledger row in one transaction, applies only increasing versions, and
refuses duplicates, reordered or downgrade batches, path-like versions, and invalid SQL without
losing previously applied versions. Re-running the full list is a no-op, never a re-execution.
Versions order lexicographically, so zero-pad numeric prefixes (`0001`, `0002`, ...).

## Dependencies

Runtime dependencies are declared in `pyproject.toml`: `fastapi`, `uvicorn`, `httpx2`, `mcp`
(1.9.x), `aiosqlite` and `pydantic` (2.11.x). All are pure Python except `pydantic-core`, which
publishes manylinux `aarch64` wheels, so the package runs on ARM64.

`requirements.txt` is a hashed lock of the runtime dependencies plus the test tools (`pytest`,
`anyio`). It is the isolated test environment, not a Core installation:

```sh
python -m venv .venv
.venv/bin/pip install --require-hashes -r requirements.txt
.venv/bin/python -m pytest -q
```

Regenerate the lock after changing `requirements.in`:

```sh
pip-compile --generate-hashes --strip-extras requirements.in
```
