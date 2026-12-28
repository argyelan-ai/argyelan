"""Migration 0252: every usage row says where it came from, and back.
Real alembic on Postgres (the CI Postgres lane)."""
from __future__ import annotations

import os
import uuid
from urllib.parse import urlsplit, urlunsplit

import pytest

from tests.test_chat_core_migration_0235 import _alembic
from tests.test_fresh_install_seed import _admin_url

# (harness, source_file) -> origin the migration gives an existing row
ROWS = {
    ("operator-session", "/h/.claude/projects/-h-w/s.jsonl"): "terminal",
    ("grok", "/h/.grok/logs/unified.jsonl"): "terminal",
    ("hermes", "/h/.hermes/state.db"): "terminal",
    ("host", "/h/.claude/projects/-h-lead/s.jsonl"): "terminal",
    # booked by the switch since ADR-125: only a keyed stand-in of the path
    ("host", "terminal:" + "a" * 64): "terminal",
    ("host", "/h/.mc/agents/boss/claude-config/projects/p/s.jsonl"): "chat",
    ("cli-bridge", "/h/.mc/agents/rex/claude-config/projects/p/s.jsonl"): "chat",
    ("cli-bridge", "/h/.mc/agents/alpha/omp-sessions/s.jsonl"): "chat",
    ("head-omp", "/h/.mc/heads/r/omp-sessions/s.jsonl"): "chat",
    ("vanilla", "bench-entry:42"): "service",
}

_SHARED = ("id, harness, model, session_id, message_uuid, input_tokens, output_tokens, "
           "cache_read_tokens, cache_write_tokens, ts, harvested_at, source_file")


@pytest.mark.postgres
async def test_existing_rows_are_placed_and_the_way_back_keeps_them():
    import asyncpg

    base = os.environ["MC_TEST_DATABASE_URL"]
    name = f"test_origin_{uuid.uuid4().hex[:8]}"
    url = urlunsplit(urlsplit(base)._replace(path=f"/{name}"))
    admin = await asyncpg.connect(_admin_url(base))
    try:
        await admin.execute(f'CREATE DATABASE "{name}"')
        _alembic(url, "upgrade", "0251_chat_projects")
        db = await asyncpg.connect(url.replace("+asyncpg", ""))
        try:
            for i, (harness, source) in enumerate(ROWS):
                await db.execute(
                    f"INSERT INTO model_usage_events ({_SHARED}) "
                    "VALUES ($1, $2, 'm', 's', $3, 1, 2, 3, 4, now(), now(), $4)",
                    uuid.uuid4(), harness, f"u{i}", source)
            await db.execute(
                f"INSERT INTO model_usage_events_removed ({_SHARED}, removed_at, reason, kept_id) "
                "VALUES ($1, 'operator-session', 'm', 's', 'gone', 1, 2, 3, 4, now(), now(), "
                "'/h/.claude/projects/-h-w/s.jsonl', now(), 'window', $2)",
                uuid.uuid4(), uuid.uuid4())

            _alembic(url, "upgrade", "0252_usage_origin")
            got = {
                (r["harness"], r["source_file"]): r["origin"]
                for r in await db.fetch("SELECT harness, source_file, origin FROM model_usage_events")
            }
            assert got == ROWS
            assert await db.fetchval("SELECT origin FROM model_usage_events_removed") == "terminal"
            with pytest.raises(asyncpg.CheckViolationError):
                await db.execute("UPDATE model_usage_events SET origin = 'elsewhere' WHERE message_uuid = 'u0'")

            _alembic(url, "downgrade", "0251_chat_projects")
            columns = {r["column_name"] for r in await db.fetch(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name IN ('model_usage_events', 'model_usage_events_removed')")}
            assert "origin" not in columns
            assert await db.fetchval("SELECT count(*) FROM model_usage_events") == len(ROWS)
            assert await db.fetchval("SELECT count(*) FROM model_usage_events_removed") == 1

            _alembic(url, "upgrade", "0252_usage_origin")
            assert await db.fetchval("SELECT count(*) FROM model_usage_events WHERE origin IS NULL") == 0
            # Run again: every row lands where it did, the keyed stand-ins in terminal too.
            assert {
                (r["harness"], r["source_file"]): r["origin"]
                for r in await db.fetch("SELECT harness, source_file, origin FROM model_usage_events")
            } == ROWS
        finally:
            await db.close()
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.close()
