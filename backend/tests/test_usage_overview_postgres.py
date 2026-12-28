"""The Insights overview on Postgres (the CI Postgres lane): the hour bucket
is ``date_trunc`` there, ``strftime`` on SQLite, so the sums, the zones and
the box hours are proven on both. Plus migration 0253 with real alembic."""
from __future__ import annotations

import os
import uuid
from urllib.parse import urlsplit, urlunsplit

import pytest

from tests.test_chat_core_migration_0235 import _alembic
from tests.test_fresh_install_seed import _admin_url
from tests.test_usage_overview import (  # noqa: F401 — collected again here, on Postgres
    test_an_answer_across_the_hour_edge_counts_once,
    test_boxes_are_the_counter_minus_every_local_row_per_hour,
    test_complete_since_on_midnight_is_that_day,
    test_days_end_at_midnight_in_the_asked_zone,
    test_measured_at_and_stale,
    test_sources_days_and_models_add_up,
)

pytestmark = pytest.mark.postgres


async def test_migration_0253_adds_the_reading_times_and_takes_them_back():
    import asyncpg

    base = os.environ["MC_TEST_DATABASE_URL"]
    name = f"test_reads_{uuid.uuid4().hex[:8]}"
    url = urlunsplit(urlsplit(base)._replace(path=f"/{name}"))
    admin = await asyncpg.connect(_admin_url(base))
    try:
        await admin.execute(f'CREATE DATABASE "{name}"')
        _alembic(url, "upgrade", "0253_usage_reads")
        db = await asyncpg.connect(url.replace("+asyncpg", ""))
        try:
            await db.execute("INSERT INTO usage_reads (reader, measured_at) VALUES ('chats', now())")
            with pytest.raises(asyncpg.UniqueViolationError):
                await db.execute("INSERT INTO usage_reads (reader, measured_at) VALUES ('chats', now())")
            with pytest.raises(asyncpg.NotNullViolationError):
                await db.execute("INSERT INTO usage_reads (reader) VALUES ('terminal')")
            _alembic(url, "downgrade", "0252_usage_origin")
            assert await db.fetchval("SELECT to_regclass('usage_reads')") is None
            _alembic(url, "upgrade", "0253_usage_reads")
            assert await db.fetchval("SELECT count(*) FROM usage_reads") == 0
        finally:
            await db.close()
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.close()
