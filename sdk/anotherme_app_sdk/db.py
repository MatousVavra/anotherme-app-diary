"""App-owned SQLite storage with an additive, app-local migration ledger.

Nothing here knows about Core's models or database. A migration is app-owned SQL, so it is trusted
code; its version is not, and is refused unless it is a short identifier with no path syntax.
"""

from __future__ import annotations

import asyncio
import re
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiosqlite

MIGRATIONS_TABLE = "app_schema_migrations"
MAX_VERSION_LENGTH = 64
_VERSION = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._+~-]*\Z")
#: SQL comments only: a migration may end with a note after its last statement.
_COMMENT = re.compile(r"--[^\n]*|/\*.*?\*/", re.DOTALL)


def _only_comments(sql: str) -> bool:
    return _COMMENT.sub("", sql).strip() == ""


def load_migrations(directory: str | Path) -> list[Migration]:
    """Read ``*.sql`` files in name order; the file stem is the version."""
    source = Path(directory)
    return [
        Migration(version=path.stem, sql=path.read_text(encoding="utf-8"))
        for path in sorted(source.glob("*.sql"))
    ]


class MigrationError(RuntimeError):
    """A migration list is unsafe, out of order, or failed to apply."""


@dataclass(frozen=True)
class Migration:
    version: str
    sql: str


class AppDatabase:
    """One application-owned SQLite connection, opened lazily and configured on first use."""

    def __init__(self, path: str | Path) -> None:
        if isinstance(path, bytes) or str(path) in {"", ":memory:"} or str(path).startswith("file:"):
            raise ValueError("path must be a filesystem path to a SQLite database file")
        self.path = Path(path)
        self._connection: aiosqlite.Connection | None = None
        self._connect_lock = asyncio.Lock()
        # One writer at a time across tasks; the transaction owner may re-enter its own lock.
        self._operation_lock = asyncio.Lock()
        self._transaction_owner: asyncio.Task[Any] | None = None

    async def _connect(self) -> aiosqlite.Connection:
        async with self._connect_lock:
            if self._connection is None:
                connection = await aiosqlite.connect(self.path, isolation_level=None)
                try:
                    connection.row_factory = aiosqlite.Row
                    # Autocommit mode: only transaction() opens an explicit unit of work.
                    await connection.execute("PRAGMA journal_mode=WAL")
                    await connection.execute("PRAGMA foreign_keys=ON")
                    await connection.execute("PRAGMA busy_timeout=5000")
                    mode = await (await connection.execute("PRAGMA journal_mode")).fetchone()
                    foreign_keys = await (
                        await connection.execute("PRAGMA foreign_keys")
                    ).fetchone()
                    busy_timeout = await (
                        await connection.execute("PRAGMA busy_timeout")
                    ).fetchone()
                    if (
                        mode is None
                        or str(mode[0]).lower() != "wal"
                        or foreign_keys is None
                        or foreign_keys[0] != 1
                        or busy_timeout is None
                        or busy_timeout[0] != 5000
                    ):
                        raise RuntimeError("SQLite WAL, foreign keys or busy timeout could not be enabled")
                except BaseException:
                    await connection.close()
                    raise
                self._connection = connection
            return self._connection

    async def close(self) -> None:
        async with self._connect_lock:
            if self._connection is not None:
                await self._connection.close()
                self._connection = None

    async def _run(
        self, operation: Callable[[aiosqlite.Connection], Awaitable[Any]]
    ) -> Any:
        """Run one statement set alone, or inside the calling task's own transaction."""
        connection = await self._connect()
        current = asyncio.current_task()
        if current is not None and self._transaction_owner is current:
            return await operation(connection)
        async with self._operation_lock:
            return await operation(connection)

    async def execute(
        self, sql: str, params: Sequence[Any] = ()
    ) -> aiosqlite.Cursor:
        async def operation(connection: aiosqlite.Connection) -> aiosqlite.Cursor:
            return await connection.execute(sql, tuple(params))

        return await self._run(operation)

    async def fetch_one(
        self, sql: str, params: Sequence[Any] = ()
    ) -> aiosqlite.Row | None:
        async def operation(connection: aiosqlite.Connection) -> aiosqlite.Row | None:
            cursor = await connection.execute(sql, tuple(params))
            try:
                return await cursor.fetchone()
            finally:
                await cursor.close()

        return await self._run(operation)

    async def fetch_all(
        self, sql: str, params: Sequence[Any] = ()
    ) -> list[aiosqlite.Row]:
        async def operation(connection: aiosqlite.Connection) -> list[aiosqlite.Row]:
            cursor = await connection.execute(sql, tuple(params))
            try:
                return list(await cursor.fetchall())
            finally:
                await cursor.close()

        return await self._run(operation)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        """One explicit write transaction, serialized against all other connection work."""
        owner = asyncio.current_task()
        if owner is not None and self._transaction_owner is owner:
            raise RuntimeError("nested transactions are not supported")
        async with self._operation_lock:
            connection = await self._connect()
            self._transaction_owner = owner
            try:
                await connection.execute("BEGIN IMMEDIATE")
                try:
                    yield connection
                except BaseException:
                    await connection.execute("ROLLBACK")
                    raise
                else:
                    await connection.execute("COMMIT")
            finally:
                self._transaction_owner = None

    async def applied_versions(self) -> list[str]:
        async def operation(connection: aiosqlite.Connection) -> list[str]:
            cursor = await connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (MIGRATIONS_TABLE,),
            )
            try:
                if await cursor.fetchone() is None:
                    return []
            finally:
                await cursor.close()
            cursor = await connection.execute(
                f"SELECT version FROM {MIGRATIONS_TABLE} ORDER BY version"
            )
            try:
                return [row[0] for row in await cursor.fetchall()]
            finally:
                await cursor.close()

        return await self._run(operation)

    async def migrate(self, migrations: Sequence[Migration]) -> list[str]:
        """Apply new versions in increasing order; return the versions applied now.

        Passing the complete list again is a no-op, never a re-execution. A version below the
        applied head, a reordered batch or a duplicate in one call is refused before any SQL runs.
        Each migration and its ledger row commit together or not at all.
        """
        checked = _checked(migrations)
        connection = await self._connect()
        await connection.execute(
            f"CREATE TABLE IF NOT EXISTS {MIGRATIONS_TABLE} "
            "(version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        applied = set(await self.applied_versions())
        head = max(applied) if applied else None
        pending: list[Migration] = []
        for migration in checked:
            if migration.version in applied:
                continue
            if head is not None and migration.version <= head:
                raise MigrationError(
                    "migration version is below the applied head; downgrade or reorder refused"
                )
            head = migration.version
            pending.append(migration)

        done: list[str] = []
        for migration in pending:
            try:
                statements = _statements(migration.sql)
                async with self.transaction() as transaction:
                    for statement in statements:
                        await transaction.execute(statement)
                    await transaction.execute(
                        f"INSERT INTO {MIGRATIONS_TABLE} (version, applied_at) VALUES (?, ?)",
                        (migration.version, datetime.now(UTC).isoformat()),
                    )
            except MigrationError:
                raise
            except Exception:
                raise MigrationError(
                    f"migration {migration.version} failed"
                ) from None
            done.append(migration.version)
        return done


def _checked(migrations: Sequence[Migration]) -> list[Migration]:
    seen: set[str] = set()
    checked: list[Migration] = []
    for migration in migrations:
        if not isinstance(migration, Migration):
            raise MigrationError("migrations must be Migration instances")
        version = migration.version
        if (
            not isinstance(version, str)
            or not version
            or len(version) > MAX_VERSION_LENGTH
            or version != version.strip()
            or ".." in version
            or "/" in version
            or "\\" in version
            or _VERSION.fullmatch(version) is None
        ):
            raise MigrationError("migration version is invalid")
        if version in seen:
            raise MigrationError("duplicate migration version")
        if not isinstance(migration.sql, str):
            raise MigrationError("migration SQL must be text")
        seen.add(version)
        checked.append(migration)
    return checked


def _statements(sql: str) -> list[str]:
    """Split a migration into statements so they share one explicit transaction.

    ``sqlite3.complete_statement`` is the standard library's own completeness check, so string
    literals, comments and trigger bodies do not end a statement early.
    """
    statements: list[str] = []
    buffer = ""
    for character in sql:
        buffer += character
        if character == ";" and sqlite3.complete_statement(buffer):
            if buffer.strip():
                statements.append(buffer)
            buffer = ""
    if buffer.strip() and not _only_comments(buffer):
        raise MigrationError("migration SQL ends with an incomplete statement")
    return statements
