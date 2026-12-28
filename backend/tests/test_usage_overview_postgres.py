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
    test_a_later_change_to_a_runtime_changes_nothing_in_the_past,
    test_a_row_gets_the_one_box_that_serves_its_model,
    test_an_enabled_runtime_wins_over_a_disabled_one,
    test_measured_at_and_stale_follow_the_real_rhythm,
    test_only_rows_booked_as_local_get_a_box,
    test_sources_days_and_models_add_up,
)

pytestmark = pytest.mark.postgres


async def test_migration_0253_places_existing_rows_and_takes_everything_back():
    import asyncpg

    base = os.environ["MC_TEST_DATABASE_URL"]
    name = f"test_reads_{uuid.uuid4().hex[:8]}"
    url = urlunsplit(urlsplit(base)._replace(path=f"/{name}"))
    admin = await asyncpg.connect(_admin_url(base))
    try:
        await admin.execute(f'CREATE DATABASE "{name}"')
        _alembic(url, "upgrade", "0252_usage_origin")
        db = await asyncpg.connect(url.replace("+asyncpg", ""))
        try:
            box_a, box_b = uuid.uuid4(), uuid.uuid4()
            for host in (box_a, box_b):
                await db.execute("INSERT INTO hosts (id, slug, display_name, kind, power_managed, enabled, ui_order, "
                                 "autostart_enabled, created_at, updated_at) VALUES ($1, $2, 'h', 'agent', false, true, 0, "
                                 "false, now(), now())", host, f"h-{host.hex[:6]}")
            runtimes = [("one-box", box_a, False), ("two-boxes", box_a, True), ("two-boxes", box_b, True),
                        ("box-and-cloud", box_a, True), ("box-and-cloud", None, True),
                        ("moved", box_a, False), ("moved", box_b, True)]
            for i, (model, host, enabled) in enumerate(runtimes):
                await db.execute(
                    "INSERT INTO runtimes (id, slug, display_name, runtime_type, endpoint, model_identifier, host_id, "
                    "power_managed, autostart_supported, role_tags, supports_tools, supports_reasoning, "
                    "supports_streaming, supports_vision, ui_order, enabled, single_instance, exclusive_memory, "
                    "created_at, updated_at) VALUES ($1, $2, 'r', 'openai_compatible', 'http://x.invalid', $3, $4, "
                    "false, false, '[]', false, false, true, false, 0, $5, false, false, now(), now())",
                    uuid.uuid4(), f"rt-{i}", model, host, enabled)
            rows = {"u1": ("Org/ONE-BOX", None, None), "u2": ("one-box", "cloud", None),
                    "u3": ("two-boxes", None, None), "u4": ("box-and-cloud", None, None),
                    "u5": ("elsewhere", None, None), "u6": ("moved", None, "mc-openai"),
                    "u7": ("vendor/one-box", None, "openrouter"), "u8": ("one-box", "local", "anthropic")}
            for uid, (model, locality, provider) in rows.items():
                await db.execute(
                    "INSERT INTO model_usage_events (id, harness, model, session_id, message_uuid, input_tokens, "
                    "output_tokens, cache_read_tokens, cache_write_tokens, ts, harvested_at, source_file, origin, "
                    "locality, provider) VALUES ($1, 'h', $2, 's', $3, 1, 2, 0, 0, now(), now(), 'f', 'chat', $4, $5)",
                    uuid.uuid4(), model, uid, locality, provider)

            _alembic(url, "upgrade", "0253_usage_reads")
            got = {r["message_uuid"]: r["box_host_id"] for r in await db.fetch(
                "SELECT message_uuid, box_host_id FROM model_usage_events")}
            assert got == {"u1": box_a, "u2": None, "u3": None, "u4": None, "u5": None,
                           "u6": box_b, "u7": None, "u8": box_a}
            await db.execute("INSERT INTO usage_reads (reader, measured_at) VALUES ('chats', now())")
            with pytest.raises(asyncpg.UniqueViolationError):
                await db.execute("INSERT INTO usage_reads (reader) VALUES ('chats')")

            _alembic(url, "downgrade", "0252_usage_origin")
            assert await db.fetchval("SELECT to_regclass('usage_reads')") is None
            columns = {r["column_name"] for r in await db.fetch(
                "SELECT column_name FROM information_schema.columns WHERE table_name IN "
                "('model_usage_events', 'model_usage_events_removed', 'runtime_token_counters')")}
            assert not columns & {"box_host_id", "gap_s", "prev_gap_s", "prev2_gap_s"}
            assert await db.fetchval("SELECT count(*) FROM model_usage_events") == len(rows)
            _alembic(url, "upgrade", "0253_usage_reads")
        finally:
            await db.close()
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.close()
