"""Migration 0255 on Postgres: what the tables of "devices a chat may use"
hold by themselves, with two connections at once, and up and down with real
alembic on a database of its own, made and dropped here (as 0246)."""
from __future__ import annotations

import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from typing import Any

from pytest import raises

from tests.test_fresh_install_seed import _admin_url
from tests.test_fs_index_postgres import pytestmark  # noqa: F401  only on the Postgres lane
from tests.test_migration_0255_chat_devices import BEFORE, TABLES, THIS
from tests.test_places_migration_0246 import _alembic, _run_alembic
from tests.test_places_postgres import _url_for

KEPT = ("hosts", "credentials", "chats", "chat_sent_messages")


@asynccontextmanager
async def _database(revision: str):
    """A new database at ``revision``: its url and a way to connect to it."""
    import asyncpg

    name = f"test_devices_{uuid.uuid4().hex[:8]}"
    url, opened = _url_for(name), []

    async def connect():
        opened.append(await asyncpg.connect(url.replace("+asyncpg", "")))
        return opened[-1]

    admin = await asyncpg.connect(_admin_url(os.environ["MC_TEST_DATABASE_URL"]))
    try:
        await admin.execute(f'CREATE DATABASE "{name}"')
        _alembic(url, "upgrade", revision)
        yield url, connect
    finally:
        for db in opened:
            await db.close()
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.close()


async def _put(db, table: str, **values: Any) -> uuid.UUID | None:
    marks = ", ".join(f"${n}" for n in range(1, len(values) + 1))
    return await db.fetchval(
        f"INSERT INTO {table} ({', '.join(values)}) VALUES ({marks}) RETURNING "
        + ("host_id" if table == "device_access" else "id"), *values.values())


async def _host(db) -> uuid.UUID:
    return await _put(db, "hosts", id=uuid.uuid4(), slug=uuid.uuid4().hex, display_name="windows-pc", kind="local", ui_order=0)


async def _credential(db) -> uuid.UUID:
    return await _put(db, "credentials", id=uuid.uuid4(), name="k", credential_type="ssh_key", encrypted_data="x")


async def _chat(db) -> uuid.UUID:
    return await _put(db, "chats", id=uuid.uuid4(), title="t", next_seq=1, pinned=False, agent_default=False)


async def _now(db, minutes: int = 0):
    return await db.fetchval("SELECT now() + make_interval(mins => $1)", minutes)


async def _access(db, host, **more: Any):
    return await _put(db, "device_access", **{
        "host_id": host, "address": f"{uuid.uuid4().hex}.example", "account": "someone", "credential_id": await _credential(db), **more})


async def _open(db, host, chat, **more: Any) -> dict[str, Any]:
    return {"id": uuid.uuid4(), "host_id": host, "host_name": "windows-pc", "chat_id": chat, "state": "open",
            "span": "hour", "opened_at": await _now(db), "until": await _now(db, 60), **more}


async def _asked(db, host, chat, **more: Any) -> dict[str, Any]:
    return {"id": uuid.uuid4(), "host_id": host, "host_name": "windows-pc", "chat_id": chat, "state": "asked",
            "asked_at": await _now(db), "ask_until": await _now(db, 1440), **more}


async def _run(db, host, visit, **more: Any) -> dict[str, Any]:
    return {"id": uuid.uuid4(), "visit_id": visit, "host_id": host, "limit_s": 600,
            "started_at": await _now(db), "holds_until": await _now(db, 11), **more}


async def _second_waits_for_first(first, one, two) -> Any:
    """``one`` in an open transaction, ``two`` meanwhile on another connection:
    it has to wait, and goes on when the first has committed."""
    deal = first.transaction()
    await deal.start()
    await one()
    late = asyncio.create_task(two())
    await asyncio.sleep(0.3)
    assert not late.done(), "the second did not wait for the first"
    await deal.commit()
    return (await asyncio.gather(late, return_exceptions=True))[0]


async def _shape(db) -> dict[str, list[str]]:
    """The three tables in the words of Postgres."""
    return {
        "columns": [str(tuple(r)) for r in await db.fetch(
            "SELECT table_name::text, column_name::text, data_type::text, character_maximum_length::int, is_nullable::text, "
            "column_default::text FROM information_schema.columns WHERE table_schema = 'public' AND table_name = ANY($1) "
            "ORDER BY 1, ordinal_position", list(TABLES))],
        "constraints": [str(tuple(r)) for r in await db.fetch(
            "SELECT conrelid::regclass::text, conname::text, pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conrelid::regclass::text = ANY($1) ORDER BY 1, 2", list(TABLES))],
        "indexes": [r["indexdef"] for r in await db.fetch(
            "SELECT indexdef FROM pg_indexes WHERE schemaname = 'public' AND tablename = ANY($1) ORDER BY indexname",
            list(TABLES))],
    }


async def test_up_down_and_up_again_changes_nothing_that_was_there():
    import asyncpg
    from sqlalchemy.dialects.postgresql import asyncpg as driver
    from sqlalchemy.schema import CreateIndex, CreateTable

    from app.models.chat_device import DeviceAccess, DeviceRun, DeviceVisit

    async with _database(BEFORE) as (url, connect):
        db = await connect()
        await _host(db), await _credential(db)
        chat = await _chat(db)
        await db.execute("INSERT INTO chat_sent_messages (id, chat_id, message_id, text, attachments, accepted_at, asked_at) "
                         "VALUES ($1, $2, 'm', 'x', '[]', now(), now())", uuid.uuid4(), chat)

        async def kept() -> dict[str, Any]:
            return {t: await db.fetchrow(f"SELECT jsonb_agg(to_jsonb(t) - 'by_mc' - 'devices_hidden' ORDER BY t.id) AS rows, "
                                         f"pg_relation_filenode('{t}') AS file FROM {t} t") for t in KEPT}

        before = await kept()
        assert all(r["rows"] for r in before.values())
        _alembic(url, "upgrade", THIS)
        await db.reload_schema_state()
        assert await kept() == before, "a row changed, or a table was rewritten"
        assert await db.fetchval("SELECT by_mc FROM chat_sent_messages") is False
        assert await db.fetchval("SELECT bool_or(devices_hidden) FROM hosts") is False
        migrated = await _shape(db)
        assert any("WHERE holds" in line for line in migrated["indexes"])
        # The shadow copies chats, sessions and events: nothing of this is there.
        assert await db.fetchval("SELECT count(*) FROM information_schema.columns WHERE table_schema = 'chat_shadow' "
                                 "AND (table_name = ANY($1) OR column_name = 'by_mc')", list(TABLES)) == 0

        _alembic(url, "downgrade", BEFORE)
        await db.reload_schema_state()
        assert await _shape(db) == {"columns": [], "constraints": [], "indexes": []}
        for gone in ("by_mc FROM chat_sent_messages", "devices_hidden FROM hosts"):
            with raises(asyncpg.UndefinedColumnError):
                await db.fetchval(f"SELECT {gone}")
        assert {t: r["rows"] for t, r in (await kept()).items()} == {t: r["rows"] for t, r in before.items()}

        # Made from the model, in the words of the driver MC uses, they are the same tables.
        deal = db.transaction()
        await deal.start()
        for model in (DeviceAccess, DeviceVisit, DeviceRun):
            await db.execute(str(CreateTable(model.__table__).compile(dialect=driver.dialect())))
            for index in model.__table__.indexes:
                await db.execute(str(CreateIndex(index).compile(dialect=driver.dialect())))
        modelled = await _shape(db)
        await deal.rollback()
        for what, lines in modelled.items():
            assert migrated[what] == lines, what

        _alembic(url, "upgrade", THIS)
        await db.reload_schema_state()
        assert await _shape(db) == migrated


async def test_two_at_once():
    import asyncpg

    async with _database(THIS) as (_, connect):
        a, b = await connect(), await connect()
        host, chat, other = await _host(a), await _chat(a), await _chat(a)

        # One window and one ask per chat and device; another chat has its own.
        for make in (_open, _asked):
            one, two = await make(a, host, chat), await make(a, host, chat)
            said = await _second_waits_for_first(
                a, lambda: _put(a, "device_visits", **one), lambda: _put(b, "device_visits", **two))
            assert isinstance(said, asyncpg.UniqueViolationError), said
            assert await _put(b, "device_visits", **await make(b, host, other))
            assert await a.fetchval("SELECT count(*) FROM device_visits WHERE chat_id = $1 AND state = $2",
                                    chat, one["state"]) == 1
        visit = await a.fetchval("SELECT id FROM device_visits WHERE chat_id = $1 AND state = 'open'", chat)
        # A window that is over stands in nobody's way.
        await a.execute("UPDATE device_visits SET state = 'lapsed', ended_at = now() WHERE id = $1", visit)
        visit = await _put(b, "device_visits", **await _open(b, host, chat))

        # One command at a time on a device, whichever chat it is from.
        one, two = await _run(a, host, visit), await _run(a, host, visit)
        said = await _second_waits_for_first(
            a, lambda: _put(a, "device_runs", **one), lambda: _put(b, "device_runs", **two))
        assert isinstance(said, asyncpg.UniqueViolationError) and said.constraint_name == "uq_device_runs_holds"
        await a.execute("UPDATE device_runs SET state = 'unknown' WHERE id = $1", one["id"])
        with raises(asyncpg.UniqueViolationError):
            await _put(b, "device_runs", **two)
        elsewhere = await _host(b)
        assert await _put(b, "device_runs", **await _run(b, elsewhere, visit))
        await a.execute("UPDATE device_runs SET holds = false WHERE id = $1", one["id"])
        assert await _put(b, "device_runs", **two) == two["id"]
        await a.execute("UPDATE device_runs SET state = 'ok', holds = false WHERE id = $1", two["id"])
        with raises(asyncpg.UniqueViolationError) as again:
            await _put(b, "device_runs", **two)
        assert again.value.constraint_name == "device_runs_pkey"

        # The one-time word counts once, and not after its time.
        redeem = ("UPDATE device_access SET setup_hash = NULL, setup_until = NULL "
                  "WHERE setup_hash = $1 AND setup_until > now() RETURNING host_id")
        await _access(a, host, setup_hash="a" * 64, setup_until=await _now(a, 15))
        await _access(a, elsewhere, setup_hash="b" * 64, setup_until=await _now(a, -1))
        got: list[Any] = []

        async def first() -> None:
            got.append(await a.fetchval(redeem, "a" * 64))

        got.append(await _second_waits_for_first(a, first, lambda: b.fetchval(redeem, "a" * 64)))
        assert got == [host, None]
        assert await b.fetchval(redeem, "b" * 64) is None


async def test_what_goes_when_something_is_deleted():
    import asyncpg

    async with _database(THIS) as (_, connect):
        db = await connect()
        host, chat = await _host(db), await _chat(db)
        await _access(db, host)
        key = await db.fetchval("SELECT credential_id FROM device_access")
        visit = await _put(db, "device_visits", **await _open(db, host, chat))
        run = await _put(db, "device_runs", **await _run(db, host, visit))

        async def left() -> tuple:
            return tuple(await db.fetchrow(
                "SELECT v.host_id, v.chat_id, r.host_id FROM device_visits v JOIN device_runs r ON r.visit_id = v.id "
                "WHERE v.id = $1 AND r.id = $2", visit, run))

        for table, row in (("hosts", host), ("credentials", key)):
            with raises(asyncpg.IntegrityConstraintViolationError) as no:
                await db.execute(f"DELETE FROM {table} WHERE id = $1", row)
            assert "device_access" in str(no.value)
        await db.execute("DELETE FROM device_access")
        assert await left() == (host, chat, host)
        await db.execute("DELETE FROM credentials WHERE id = $1", key)
        await db.execute("DELETE FROM hosts WHERE id = $1", host)
        assert await left() == (None, chat, None)
        await db.execute("DELETE FROM chats WHERE id = $1", chat)
        assert await left() == (None, None, None)
        await db.execute("DELETE FROM device_visits WHERE id = $1", visit)
        assert await db.fetchval("SELECT count(*) FROM device_runs") == 0


async def test_every_check_refuses_a_wrong_value():
    import asyncpg

    async with _database(THIS) as (_, connect):
        db = await connect()
        host, chat = await _host(db), await _chat(db)
        visit = await _put(db, "device_visits", **await _open(db, host, chat))
        soon = await _now(db, 15)
        wrong: list[tuple[str, str, dict[str, Any]]] = [
            ("device_access", "ck_device_access_system", {"system": "plan9"}),
            ("device_access", "ck_device_access_state", {"state": "dreaming"}),
            ("device_access", "ck_device_access_check_result", {"check_result": "maybe"}),
            ("device_access", "ck_device_access_ready", {"state": "ready"}),
            ("device_access", "ck_device_access_setup", {"setup_hash": "a" * 64}),
            ("device_access", "ck_device_access_setup", {"setup_until": soon}),
            ("device_access", "ck_device_access_removing", {"state": "removing"}),
            ("device_access", "ck_device_access_removing_no_word",
             {"state": "removing", "removing_since": soon, "setup_hash": "a" * 64, "setup_until": soon}),
            ("device_access", "ck_device_access_host_key", {"host_key": "ssh-rsa AAAA"}),
            ("device_access", "ck_device_access_host_key", {"host_key": "ssh-ed25519 AAAA windows-pc"}),
            ("device_access", "ck_device_access_address", {"address": "Windows-PC.example"}),
            ("device_visits", "ck_device_visits_state", {"state": "dreaming", "ended_at": soon}),
            ("device_visits", "ck_device_visits_ended_at", {"state": "declined"}),
            ("device_visits", "ck_device_visits_ended_at", {"ended_at": soon}),
            ("device_visits", "ck_device_visits_ended", {"state": "ended", "ended_at": soon}),
            ("device_visits", "ck_device_visits_wants", {"wants": "all"}),
            ("device_visits", "ck_device_visits_span", {"span": "forever"}),
            ("device_visits", "ck_device_visits_ended_why", {"ended_why": "bored"}),
            ("device_visits", "ck_device_visits_open", {"until": None}),
            ("device_visits", "ck_device_visits_open", {"opened_at": None}),
            ("device_visits", "ck_device_visits_open", {"span": None}),
            ("device_visits", "ck_device_visits_asked", {"state": "asked", "ask_until": soon}),
            ("device_visits", "ck_device_visits_asked", {"state": "asked", "asked_at": soon}),
            ("device_runs", "ck_device_runs_state", {"state": "dreaming", "holds": False}),
            *(("device_runs", "ck_device_runs_done_lets_go", {"state": state}) for state in ("ok", "failed", "stopped")),
            ("device_runs", "ck_device_runs_running_holds", {"holds": False}),
            ("device_runs", "ck_device_runs_limit", {"limit_s": 601}),
            ("device_runs", "ck_device_runs_limit", {"limit_s": 0}),
        ]
        for table, check, values in wrong:
            with raises(asyncpg.CheckViolationError) as no:
                if table == "device_access":
                    await _access(db, host, **values)
                elif table == "device_visits":
                    await _put(db, table, **await _open(db, host, await _chat(db), **values))
                else:
                    await _put(db, table, **await _run(db, host, visit, **values))
            assert no.value.constraint_name == check, values
        # No check without a wrong value above.
        there = await db.fetch("SELECT conname FROM pg_constraint WHERE contype = 'c' AND conrelid::regclass::text = ANY($1)",
                               list(TABLES))
        assert {r["conname"] for r in there} == {check for _, check, _ in wrong}
        # The right ones go in, also an exit code of Windows.
        await _access(db, host, state="ready", host_key="ssh-ed25519 AAAA", address="windows-pc.example",
                      setup_hash="a" * 64, setup_until=soon)
        await _access(db, await _host(db), state="removing", removing_since=soon)
        for more in (*({"state": "ended", "ended_at": soon, "ended_why": why} for why in ("person", "switched_off", "lengthened")),
                     {"state": "declined", "ended_at": soon},
                     {"state": "lapsed", "ended_at": soon}):
            await _put(db, "device_visits", **await _open(db, host, chat, **more))
        await _put(db, "device_visits", **await _asked(db, host, chat))
        for more in ({"state": "failed", "exit_code": 2**32 - 1}, {"state": "ok", "exit_code": 0}, {"state": "stopped"},
                     {"state": "unknown"}):
            await _put(db, "device_runs", **await _run(db, host, visit, holds=False, **more))
        await _put(db, "device_runs", **await _run(db, host, visit, state="unknown"))


async def test_one_machine_is_one_device():
    import asyncpg

    key = "ssh-ed25519 AAAA"
    async with _database(THIS) as (_, connect):
        a, b = await connect(), await connect()
        for what, value, name in (("host_key", key, "uq_device_access_host_key"),
                                  ("address", "192.0.2.20", "uq_device_access_address")):
            one, two = await _host(a), await _host(a)
            said = await _second_waits_for_first(
                a, lambda: _access(a, one, **{what: value}), lambda: _access(b, two, **{what: value}))
            assert isinstance(said, asyncpg.UniqueViolationError) and said.constraint_name == name, said
            assert await b.fetchval(f"SELECT count(*) FROM device_access WHERE {what} = $1", value) == 1
        # Another machine may have got the address of one that is being removed.
        await a.execute("UPDATE device_access SET state = 'removing', removing_since = now() WHERE address = '192.0.2.20'")
        assert await _access(b, two, address="192.0.2.20") == two
        # Two without a key do not stand in each other's way.
        assert await a.fetchval("SELECT count(*) FROM device_access WHERE host_key IS NULL") == 2


async def test_going_back_is_refused_while_a_device_has_access():
    async with _database(THIS) as (url, connect):
        db = await connect()
        host = await _host(db)
        await _access(db, host)
        await _put(db, "device_visits", **await _open(db, host, await _chat(db)))
        shape = await _shape(db)
        done = _run_alembic(url, "downgrade", BEFORE)
        assert done.returncode != 0 and "1 devices have access" in done.stdout + done.stderr
        assert await _shape(db) == shape
        assert await db.fetchval("SELECT host_id FROM device_access") == host
        assert await db.fetchval("SELECT version_num FROM alembic_version") == THIS
        # The record of visits alone does not stop it.
        await db.execute("DELETE FROM device_access")
        _alembic(url, "downgrade", BEFORE)
        assert (await _shape(db))["columns"] == []
