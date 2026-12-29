"""The cost split on Postgres (the CI Postgres lane), and migration 0254 with
real alembic: up, down and up again without touching one booked cost."""
from __future__ import annotations

import os
import uuid
from urllib.parse import urlsplit, urlunsplit

import pytest

from tests.test_chat_core_migration_0235 import _alembic
from tests.test_cost_by_kind import (  # noqa: F401 — collected again here, on Postgres
    test_a_price_change_in_the_week_shows_no_price_but_the_right_sum,
    test_an_hour_in_the_cache_costs_its_own_price,
    test_box_traffic_and_the_chats_on_it_share_the_parts,
    test_every_kind_has_its_tokens_its_price_and_its_money,
    test_filling_goes_piece_by_piece_newest_first_and_on_after_a_stop,
    test_filling_in_the_split_never_changes_a_cost,
    test_recompute_writes_cost_and_split_together,
    test_the_cleanup_copies_the_new_columns,
    test_the_parts_add_up_for_every_model_and_week,
)
from tests.test_fresh_install_seed import _admin_url

pytestmark = pytest.mark.postgres

NEW = {"cache_write_1h_tokens", "cost_fresh_usd", "cost_cache_read_usd", "cost_cache_write_5m_usd",
       "cost_cache_write_1h_usd"}
_OLD_PRICE = ("model_pattern, input_per_mtok, output_per_mtok, cache_read_per_mtok, cache_write_per_mtok, currency, "
              "valid_from, priority, note")


async def test_migration_0254_there_back_and_there_again():
    import asyncpg

    base = os.environ["MC_TEST_DATABASE_URL"]
    name = f"test_kinds_{uuid.uuid4().hex[:8]}"
    url = urlunsplit(urlsplit(base)._replace(path=f"/{name}"))
    admin = await asyncpg.connect(_admin_url(base))
    try:
        await admin.execute(f'CREATE DATABASE "{name}"')
        _alembic(url, "upgrade", "0253_usage_reads")
        db = await asyncpg.connect(url.replace("+asyncpg", ""))
        try:
            shared = ("id, harness, model, session_id, message_uuid, input_tokens, output_tokens, cache_read_tokens, "
                      "cache_write_tokens, cost_usd, ts, harvested_at, source_file")
            for i, cost in enumerate((0.1 + 0.2, 0.0, None)):
                await db.execute(f"INSERT INTO model_usage_events ({shared}) VALUES "
                                 "($1, 'h', 'claude-opus-5-6', 's', $2, 1, 2, 3, 4, $3, now(), now(), 'f')",
                                 uuid.uuid4(), f"u{i}", cost)
            await db.execute(f"INSERT INTO model_usage_events_removed ({shared}, removed_at, reason, kept_id) VALUES "
                             "($1, 'h', 'm', 's', 'gone', 1, 2, 3, 4, 0.7, now(), now(), 'f', now(), 'window', $2)",
                             uuid.uuid4(), uuid.uuid4())
            # The operator edited one price, and a model that is not Claude's.
            await db.execute("UPDATE model_prices SET input_per_mtok = 3.5, note = 'mine' "
                             "WHERE model_pattern = 'claude-opus-5-6*'")

            async def usage():
                return [tuple(r) for r in await db.fetch(
                    f"SELECT {shared} FROM model_usage_events UNION ALL SELECT {shared} FROM model_usage_events_removed "
                    "ORDER BY message_uuid")]

            async def prices(where="true"):
                return [tuple(r) for r in await db.fetch(
                    f"SELECT {_OLD_PRICE} FROM model_prices WHERE {where} ORDER BY model_pattern, valid_from")]

            usage_before, prices_before = await usage(), await prices()
            not_haiku = "model_pattern <> 'claude-haiku-5-5*'"
            edited_before = await prices(not_haiku)

            async def check_up():
                assert await usage() == usage_before
                assert await prices(not_haiku) == edited_before  # only the new field was set
                rows = await db.fetch("SELECT * FROM model_prices")
                for r in rows:
                    want = 2 * r["input_per_mtok"] if "claude" in r["model_pattern"] else None
                    assert r["cache_write_1h_per_mtok"] == want, r["model_pattern"]
                base_row, long_row = sorted((r for r in rows if r["model_pattern"] == "claude-haiku-5-5*"),
                                            key=lambda r: r["prompt_over_tokens"])
                assert [long_row[k] for k in ("input_per_mtok", "output_per_mtok", "cache_read_per_mtok",
                                              "cache_write_per_mtok", "cache_write_1h_per_mtok")] == [
                    0.5, 2.5, 0.05, 0.625, 1.0]
                assert (base_row["prompt_over_tokens"], long_row["prompt_over_tokens"]) == (0, 100_000)
                assert (long_row["priority"], long_row["valid_from"]) == (base_row["priority"], base_row["valid_from"])
                assert "too low" not in base_row["note"]
                for table in ("model_usage_events", "model_usage_events_removed"):
                    for column in NEW:
                        assert await db.fetchval(f"SELECT count({column}) FROM {table}") == 0

            _alembic(url, "upgrade", "0254_cost_by_kind")
            await check_up()
            await db.execute("INSERT INTO usage_reads (reader, measured_at) VALUES ('cost_parts', now()), ('chats', now())")
            await db.execute("UPDATE model_usage_events SET cost_fresh_usd = 0.1")

            _alembic(url, "downgrade", "0253_usage_reads")
            columns = {r["column_name"] for r in await db.fetch(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name IN ('model_usage_events', 'model_usage_events_removed', 'model_prices')")}
            assert not columns & (NEW | {"cache_write_1h_per_mtok", "prompt_over_tokens"})
            assert await usage() == usage_before and await prices() == prices_before
            assert [r["reader"] for r in await db.fetch("SELECT reader FROM usage_reads")] == ["chats"]

            _alembic(url, "upgrade", "0254_cost_by_kind")
            await check_up()
        finally:
            await db.close()
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.close()


async def test_without_a_haiku_row_there_is_none_for_long_prompts():
    import asyncpg

    base = os.environ["MC_TEST_DATABASE_URL"]
    name = f"test_haiku_{uuid.uuid4().hex[:8]}"
    url = urlunsplit(urlsplit(base)._replace(path=f"/{name}"))
    admin = await asyncpg.connect(_admin_url(base))
    try:
        await admin.execute(f'CREATE DATABASE "{name}"')
        _alembic(url, "upgrade", "0253_usage_reads")
        db = await asyncpg.connect(url.replace("+asyncpg", ""))
        try:
            await db.execute("DELETE FROM model_prices WHERE model_pattern = 'claude-haiku-5-5*'")
            _alembic(url, "upgrade", "0254_cost_by_kind")
            assert await db.fetchval("SELECT count(*) FROM model_prices WHERE prompt_over_tokens > 0") == 0
        finally:
            await db.close()
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.close()
