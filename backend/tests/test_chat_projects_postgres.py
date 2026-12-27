"""ADR-124 on Postgres: migration 0251 up and down on a database of its own,
and one copy however many processes begin it (real advisory locks)."""
from __future__ import annotations

import asyncio
import os
import uuid

import fakeredis.aioredis
from pytest import raises

from app.services import project_base
from app.services.place_locks import PgLocks
from tests.conftest import test_engine
from tests.place_fakes import build, make_place, make_runtime, row
from tests.project_kit import hub, make_repo, with_hub
from tests.test_chat_projects_migration_0251 import COLUMNS
from tests.test_fresh_install_seed import _admin_url
from tests.test_fs_index_postgres import pytestmark  # noqa: F401  only on the Postgres lane
from tests.test_places_migration_0246 import _alembic
from tests.test_places_postgres import _url_for


async def test_up_and_down_with_a_place_and_a_disconnected_repository():
    import asyncpg
    from sqlalchemy.dialects import postgresql

    from app.models.chat_place import ChatPlace

    name = f"test_projects_{uuid.uuid4().hex[:8]}"
    url = _url_for(name)
    admin = await asyncpg.connect(_admin_url(os.environ["MC_TEST_DATABASE_URL"]))
    try:
        await admin.execute(f'CREATE DATABASE "{name}"')
        _alembic(url, "upgrade", "0250_count_each_answer_once")
        db = await asyncpg.connect(url.replace("+asyncpg", ""))
        try:
            place, repo = uuid.uuid4(), uuid.uuid4()
            await db.execute("INSERT INTO places (id, state) VALUES ($1, 'on')", place)
            _alembic(url, "upgrade", "0251_chat_projects")
            await db.reload_schema_state()
            cols = {r["column_name"]: r for r in await db.fetch(
                "SELECT column_name, is_nullable, column_default, format_type(a.atttypid, a.atttypmod) AS type "
                "FROM information_schema.columns c JOIN pg_attribute a ON a.attrelid = 'places'::regclass "
                "AND a.attname = c.column_name WHERE c.table_name = 'places'")}
            for column in COLUMNS:
                assert (cols[column]["is_nullable"], cols[column]["column_default"]) == ("YES", None), column
                want = ChatPlace.__table__.columns[column].type.compile(dialect=postgresql.dialect()).lower()
                assert cols[column]["type"].replace("character varying", "varchar") == want, column
            assert await db.fetchval("SELECT copy_state FROM places WHERE id = $1", place) is None
            for column in ("copy_state", "proposal_state"):
                with raises(asyncpg.CheckViolationError):
                    await db.execute(f"UPDATE places SET {column} = 'dreaming' WHERE id = $1", place)
            await db.execute("INSERT INTO repos (id, full_name, url, default_branch, visibility, is_active, source) "
                             "VALUES ($1, 'a/b', 'x', 'main', 'private', true, 'imported')", repo)
            await db.execute("UPDATE places SET repo_id = $1, project_branch = 'main', copy_state = 'ready' WHERE id = $2",
                             repo, place)
            await db.execute("DELETE FROM repos WHERE id = $1", repo)
            left = await db.fetchrow("SELECT repo_id, project_branch FROM places WHERE id = $1", place)
            assert (left["repo_id"], left["project_branch"]) == (None, "main")

            _alembic(url, "downgrade", "0250_count_each_answer_once")
            await db.reload_schema_state()
            with raises(asyncpg.UndefinedColumnError):
                await db.fetchval("SELECT copy_state FROM places")
            assert await db.fetchval("SELECT state FROM places WHERE id = $1", place) == "on"
            _alembic(url, "upgrade", "0251_chat_projects")
        finally:
            await db.close()
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.close()


async def test_two_processes_and_a_start_make_one_copy(tmp_path, monkeypatch):
    """Backend and worker begin the same copy while a message starts the place."""
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    github = hub(tmp_path, monkeypatch)
    github.make("acme/website", {"README.md": "one"})
    made, real = [], project_base.make_copy
    monkeypatch.setattr(project_base, "make_copy", lambda *a: made.append(1) or real(*a))
    managers = []
    for _ in range(2):
        manager, docker, *_rest = build(tmp_path, locks=PgLocks(test_engine), redis=redis)
        with_hub(manager, github, tmp_path)

        async def hand_over():
            pass

        manager.hand_over_waiting = hand_over
        managers.append((manager, docker))
    repo, runtime = await make_repo("acme/website"), await make_runtime()
    pid = await make_place(runtime, repo_id=repo.id, project_name="acme/website", project_branch="main",
                           copy_state="fetching")
    outcomes = await asyncio.gather(*[m.projects.bring(pid) for m, _ in managers for _ in range(3)],
                                    *[m.ensure_on(pid) for m, _ in managers])
    for manager, _ in managers:
        await manager.projects.settled()
    assert made == [1] and {o.status for o in outcomes if o is not None} <= {"waiting", "ready"}
    r = await row(pid)
    assert r.copy_state == "ready" and r.copied_at is not None
    folder = managers[0][0].folder(pid)
    assert (folder / "work/project/README.md").read_text() == "one" and not list(folder.glob("project-part-*"))
    assert (await managers[0][0].ensure_on(pid)).status == "ready"
    await redis.aclose()
    # git asked for MC's key over the app's own engine: its connections belong
    # to this test's loop, and the next test must not find them in the pool.
    from app.database import engine

    await engine.dispose()
