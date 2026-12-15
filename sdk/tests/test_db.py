"""AppDatabase: SQLite pragmas, parameterized access, explicit transactions, additive migrations."""

from __future__ import annotations

import asyncio
import sqlite3

import pytest

from anotherme_app_sdk import AppDatabase, Migration, MigrationError, load_migrations


@pytest.fixture
async def db(tmp_path):
    database = AppDatabase(tmp_path / "app.db")
    yield database
    await database.close()


def notes_migration(version: str = "0001_initial") -> Migration:
    return Migration(
        version,
        "CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT NOT NULL);",
    )


@pytest.mark.anyio
async def test_connection_pragmas_are_applied_and_verified(db) -> None:
    await db.execute("CREATE TABLE probe (id INTEGER)")

    mode = await db.fetch_one("PRAGMA journal_mode")
    foreign_keys = await db.fetch_one("PRAGMA foreign_keys")
    busy_timeout = await db.fetch_one("PRAGMA busy_timeout")

    assert mode[0].lower() == "wal"
    assert foreign_keys[0] == 1
    assert busy_timeout[0] == 5000


@pytest.mark.anyio
async def test_values_are_parameterized_not_interpolated(db) -> None:
    await db.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT NOT NULL)")
    hostile = "x'); DROP TABLE notes; --"

    cursor = await db.execute("INSERT INTO notes (body) VALUES (?)", (hostile,))
    row = await db.fetch_one("SELECT body FROM notes WHERE id = ?", (cursor.lastrowid,))
    remaining = await db.fetch_one(
        "SELECT count(*) FROM sqlite_master WHERE type = 'table' AND name = 'notes'"
    )

    assert row["body"] == hostile
    assert remaining[0] == 1


@pytest.mark.anyio
async def test_execute_commits_outside_a_transaction(db) -> None:
    await db.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")
    await db.execute("INSERT INTO notes (body) VALUES (?)", ("kept",))

    assert (await db.fetch_one("SELECT count(*) FROM notes"))[0] == 1


@pytest.mark.anyio
async def test_transaction_commit(db) -> None:
    await db.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")

    async with db.transaction() as connection:
        await connection.execute("INSERT INTO notes (body) VALUES (?)", ("committed",))

    assert (await db.fetch_one("SELECT body FROM notes"))[0] == "committed"


@pytest.mark.anyio
async def test_transaction_rollback(db) -> None:
    await db.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")

    with pytest.raises(RuntimeError):
        async with db.transaction() as connection:
            await connection.execute("INSERT INTO notes (body) VALUES (?)", ("lost",))
            raise RuntimeError("fail the unit of work")

    assert (await db.fetch_one("SELECT count(*) FROM notes"))[0] == 0


@pytest.mark.anyio
async def test_nested_transaction_is_refused(db) -> None:
    async with db.transaction():
        with pytest.raises(RuntimeError):
            async with db.transaction():
                pass


@pytest.mark.anyio
async def test_foreign_keys_are_enforced(db) -> None:
    await db.execute("CREATE TABLE parent (id INTEGER PRIMARY KEY)")
    await db.execute(
        "CREATE TABLE child (id INTEGER PRIMARY KEY, parent_id INTEGER REFERENCES parent(id))"
    )

    with pytest.raises(sqlite3.IntegrityError):
        await db.execute("INSERT INTO child (parent_id) VALUES (?)", (99,))


@pytest.mark.anyio
async def test_migrations_apply_in_order_once(db) -> None:
    migrations = [
        notes_migration(),
        Migration("0002_tags", "ALTER TABLE notes ADD COLUMN tag TEXT;"),
    ]

    first = await db.migrate(migrations)
    second = await db.migrate(migrations)

    assert first == ["0001_initial", "0002_tags"]
    assert second == []
    assert await db.applied_versions() == ["0001_initial", "0002_tags"]


@pytest.mark.anyio
async def test_multiple_statements_in_one_migration(db) -> None:
    applied = await db.migrate(
        [
            Migration(
                "0001_initial",
                "CREATE TABLE notes (id INTEGER PRIMARY KEY);"
                "CREATE INDEX notes_id ON notes (id);"
                "INSERT INTO notes (id) VALUES (1);",
            )
        ]
    )

    assert applied == ["0001_initial"]
    assert (await db.fetch_one("SELECT count(*) FROM notes"))[0] == 1


@pytest.mark.anyio
async def test_a_migration_may_end_with_a_comment(db) -> None:
    """A trailing note after the last statement is not an unfinished statement."""
    applied = await db.migrate(
        [
            Migration(
                "0001_initial",
                "CREATE TABLE notes (id INTEGER PRIMARY KEY);\n-- a note for the next reader\n",
            )
        ]
    )

    assert applied == ["0001_initial"]
    assert await db.fetch_one("SELECT name FROM sqlite_master WHERE name = 'notes'") is not None


@pytest.mark.anyio
async def test_duplicate_versions_in_one_call_are_refused(db) -> None:
    with pytest.raises(MigrationError):
        await db.migrate([notes_migration(), notes_migration()])

    assert await db.applied_versions() == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    "version",
    ["", "0001/../etc", "../0001", "0001\\..\\x", "0001/02", "0001 02", "0001\n", "v" * 65, ".."],
)
async def test_unsafe_versions_are_refused(db, version: str) -> None:
    with pytest.raises(MigrationError):
        await db.migrate([Migration(version, "SELECT 1;")])

    assert await db.applied_versions() == []


@pytest.mark.anyio
async def test_downgrade_is_refused(db) -> None:
    await db.migrate([Migration("0002_tags", "CREATE TABLE tags (id INTEGER);")])

    with pytest.raises(MigrationError):
        await db.migrate([notes_migration()])

    assert await db.applied_versions() == ["0002_tags"]


@pytest.mark.anyio
async def test_out_of_order_batch_applies_nothing(db) -> None:
    with pytest.raises(MigrationError):
        await db.migrate(
            [
                Migration("0002_tags", "CREATE TABLE tags (id INTEGER);"),
                notes_migration(),
            ]
        )

    assert await db.applied_versions() == []
    assert (
        await db.fetch_one("SELECT name FROM sqlite_master WHERE name = 'tags'")
    ) is None


@pytest.mark.anyio
async def test_invalid_sql_rolls_back_only_that_migration(db) -> None:
    broken = Migration(
        "0002_broken",
        "CREATE TABLE half (id INTEGER);"
        "INSERT INTO missing_table (id) VALUES (1);",
    )

    with pytest.raises(MigrationError):
        await db.migrate([notes_migration(), broken])

    assert await db.applied_versions() == ["0001_initial"]
    assert (
        await db.fetch_one("SELECT name FROM sqlite_master WHERE name = 'half'")
    ) is None
    assert (
        await db.fetch_one("SELECT name FROM sqlite_master WHERE name = 'notes'")
    ) is not None


@pytest.mark.anyio
async def test_incomplete_statement_is_refused_and_rolled_back(db) -> None:
    with pytest.raises(MigrationError):
        await db.migrate([Migration("0001_bad", "CREATE TABLE t (id INTEGER); SELECT")])

    assert await db.applied_versions() == []


@pytest.mark.anyio
async def test_concurrent_transactions_serialize_instead_of_nesting(db) -> None:
    await db.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")
    entered = asyncio.Event()
    release = asyncio.Event()
    order: list[str] = []

    async def first() -> None:
        async with db.transaction() as connection:
            await connection.execute("INSERT INTO notes (body) VALUES ('first')")
            entered.set()
            await release.wait()
            order.append("first")

    async def second() -> None:
        await entered.wait()
        async with db.transaction() as connection:
            await connection.execute("INSERT INTO notes (body) VALUES ('second')")
            order.append("second")

    first_task = asyncio.create_task(first())
    await entered.wait()
    second_task = asyncio.create_task(second())
    await asyncio.sleep(0.1)
    release.set()
    await asyncio.gather(first_task, second_task)

    assert order == ["first", "second"]
    assert [row["body"] for row in await db.fetch_all("SELECT body FROM notes ORDER BY id")] == [
        "first",
        "second",
    ]


@pytest.mark.anyio
async def test_execute_cannot_join_another_tasks_transaction(db) -> None:
    await db.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")
    entered = asyncio.Event()
    attempted = asyncio.Event()

    async def rollback_transaction() -> None:
        with pytest.raises(RuntimeError):
            async with db.transaction() as connection:
                await connection.execute("INSERT INTO notes (body) VALUES ('rolled back')")
                entered.set()
                await attempted.wait()
                raise RuntimeError("rollback this unit of work")

    async def independent_write() -> None:
        await entered.wait()
        attempted.set()
        await db.execute("INSERT INTO notes (body) VALUES ('persisted')")

    await asyncio.gather(
        asyncio.create_task(rollback_transaction()),
        asyncio.create_task(independent_write()),
    )

    assert [row["body"] for row in await db.fetch_all("SELECT body FROM notes")] == [
        "persisted"
    ]


@pytest.mark.anyio
async def test_applied_versions_cannot_read_inside_another_tasks_transaction(db) -> None:
    await db.migrate([notes_migration()])
    entered = asyncio.Event()
    release = asyncio.Event()

    async def rollback_migration() -> None:
        with pytest.raises(RuntimeError):
            async with db.transaction() as connection:
                await connection.execute(
                    "INSERT INTO app_schema_migrations (version, applied_at)"
                    " VALUES ('0002_lost', 'now')"
                )
                entered.set()
                await release.wait()
                raise RuntimeError("rollback this unit of work")

    task = asyncio.create_task(rollback_migration())
    await entered.wait()
    probe = asyncio.create_task(db.applied_versions())
    try:
        await asyncio.sleep(0.1)
        assert not probe.done()
    finally:
        release.set()
    assert await probe == ["0001_initial"]
    await task


@pytest.mark.anyio
async def test_transaction_owner_can_use_database_helpers(db) -> None:
    await db.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")

    async with db.transaction():
        await db.execute("INSERT INTO notes (body) VALUES ('owner')")

    assert (await db.fetch_one("SELECT body FROM notes"))[0] == "owner"


def test_in_memory_database_is_refused() -> None:
    with pytest.raises(ValueError):
        AppDatabase(":memory:")


def test_load_migrations_reads_sql_files_in_name_order(tmp_path) -> None:
    (tmp_path / "0002_second.sql").write_text("SELECT 2;", encoding="utf-8")
    (tmp_path / "0001_first.sql").write_text("SELECT 1;", encoding="utf-8")
    (tmp_path / "notes.txt").write_text("ignored", encoding="utf-8")

    migrations = load_migrations(tmp_path)

    assert [(item.version, item.sql) for item in migrations] == [
        ("0001_first", "SELECT 1;"),
        ("0002_second", "SELECT 2;"),
    ]
