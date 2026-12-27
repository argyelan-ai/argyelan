"""Migration 0250: prices of the newest Claude models, removed rows and back.
SQLite, and the way back once more with the real alembic on Postgres."""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit, urlunsplit

import pytest
import sqlalchemy as sa

from app.models.model_usage import ModelPrice, ModelUsageEvent, ModelUsageRemoved
from app.services.token_harvester import match_price
from tests.test_chat_core_migration_0235 import _alembic
from tests.test_chat_record_migration_0229 import _load, _run
from tests.test_fresh_install_seed import _admin_url
from tests.test_migration_0203_claude5_prices import _baseline, _migrated_rows

NOW = datetime(2026, 12, 27, 12, tzinfo=timezone.utc)
FIELDS = ("input_per_mtok", "output_per_mtok", "cache_read_per_mtok", "cache_write_per_mtok")


@pytest.fixture
def conn():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as c:
        for table in ("agents", "tasks"):
            c.execute(sa.text(f"CREATE TABLE {table} (id CHAR(32) PRIMARY KEY)"))
        ModelPrice.__table__.create(c)
        cols = [sa.Column(x.name, x.type, primary_key=x.primary_key)
                for x in ModelUsageEvent.__table__.columns if x.name != "message_id"]
        table = sa.Table("model_usage_events", sa.MetaData(), *cols)
        table.create(c)
        sa.Index("uq_uuid", table.c.message_uuid, unique=True).create(c)
        yield c


def _price(prices, model, ts=NOW):
    info = match_price(model, ts, prices)
    return info and tuple(info[f] for f in FIELDS)


def _prices(conn) -> list[ModelPrice]:
    return [ModelPrice(**row) for row in conn.execute(ModelPrice.__table__.select()).mappings()]


def _seed_prices(conn):
    for p in _baseline() + _migrated_rows():
        conn.execute(ModelPrice.__table__.insert().values(**p.model_dump()))


def test_new_models_get_the_list_price_and_older_ones_do_not_move(conn):
    _seed_prices(conn)
    before = _prices(conn)
    rev = _load("0250_count_each_answer_once")
    assert rev.down_revision == "0249_places_renewed_at"
    _run(conn, rev, "upgrade")
    after = _prices(conn)
    assert _price(after, "claude-opus-5-6") == (4.0, 20.0, 0.20, 5.0)
    assert _price(after, "claude-fable-5-2") == (8.0, 40.0, 0.20, 10.0)
    assert _price(after, "claude-sonnet-5-5") == (2.0, 10.0, 0.10, 2.5)
    assert _price(after, "claude-sonnet-5-6") == (2.0, 10.0, 0.10, 2.5)
    assert _price(after, "claude-haiku-5-5") == (0.10, 0.50, 0.01, 0.125)
    assert _price(after, "grok-4.7") is None
    for model in ("claude-opus-5", "claude-opus-5-5", "claude-opus-4-8", "claude-sonnet-5",
                  "claude-sonnet-4-6", "claude-fable-5", "claude-fable-5-1",
                  "claude-haiku-4-5-20251001", "glm-5.1", "qwen3-coder-next"):
        for ts in (NOW, NOW - timedelta(days=200)):
            assert _price(after, model, ts) == _price(before, model, ts) is not None, model

    _run(conn, rev, "downgrade")
    assert {p.id for p in _prices(conn)} == {p.id for p in before}


@pytest.mark.parametrize("model, first_seen, before", [
    ("claude-opus-5-6", (2026, 12, 22), (5.0, 25.0, 0.50, 6.25)),
    ("claude-fable-5-2", (2026, 11, 12), (10.0, 50.0, 1.0, 12.5)),
    ("claude-sonnet-5-5", (2026, 10, 24), (2.0, 10.0, 0.20, 2.5)),
    ("claude-haiku-5-5", (2026, 12, 22), None),
])
def test_the_price_is_valid_from_the_day_before_the_first_use(conn, model, first_seen, before):
    _seed_prices(conn)
    _run(conn, _load("0250_count_each_answer_once"), "upgrade")
    prices, day = _prices(conn), datetime(*first_seen, tzinfo=timezone.utc)
    new = _price(prices, model)
    assert new != before
    assert _price(prices, model, day - timedelta(days=1)) == new
    assert _price(prices, model, day - timedelta(days=1, seconds=1)) == before


def test_a_price_set_by_hand_stays(conn):
    own = ModelPrice(id=uuid.uuid4(), model_pattern="claude-opus-5-6*", input_per_mtok=1.0,
                     priority=90, valid_from=NOW - timedelta(days=9), note="mine")
    conn.execute(ModelPrice.__table__.insert().values(**own.model_dump()))
    rev = _load("0250_count_each_answer_once")
    _run(conn, rev, "upgrade")
    assert _price(_prices(conn), "claude-opus-5-6")[0] == 1.0
    _run(conn, rev, "downgrade")
    assert [p.note for p in _prices(conn)] == ["mine"]


def test_downgrade_puts_the_removed_rows_back(conn):
    rev = _load("0250_count_each_answer_once")
    agent = uuid.uuid4()
    conn.execute(sa.text("INSERT INTO agents VALUES (:a)"), {"a": agent.hex})
    _run(conn, rev, "upgrade")
    base = dict(harness="host", model="m", session_id="s", input_tokens=1, output_tokens=2,
                cache_read_tokens=3, cache_write_tokens=4, cost_usd=0.5, ts=NOW, harvested_at=NOW,
                source_file="/f")
    kept = uuid.uuid4()
    conn.execute(ModelUsageEvent.__table__.insert().values(
        id=kept, message_uuid="kept", message_id="m1|r1", **base))
    # "gone" was booked again by an older version and removed a second time;
    # "kept" was removed once and stands in the usage table again.
    conn.execute(ModelUsageRemoved.__table__.insert(), [
        dict(id=uuid.uuid4(), message_uuid=u, agent_id=agent, task_id=uuid.uuid4(),
             removed_at=NOW + timedelta(hours=h), reason="transcript", kept_id=kept,
             **{**base, "cost_usd": cost})
        for u, h, cost in (("gone", 1, 9.0), ("gone", 0, 0.5), ("kept", 0, 9.0))])

    _run(conn, rev, "downgrade")
    rows = conn.execute(sa.text(
        "SELECT message_uuid, agent_id, task_id, cost_usd FROM model_usage_events ORDER BY 1")).all()
    assert rows == [("gone", agent.hex, None, 0.5), ("kept", None, None, 0.5)]
    assert not sa.inspect(conn).has_table("model_usage_events_removed")
    assert "message_id" not in {c["name"] for c in sa.inspect(conn).get_columns("model_usage_events")}
    _run(conn, rev, "upgrade")


@pytest.mark.postgres
async def test_postgres_way_back_with_a_line_removed_twice():
    import asyncpg

    base = os.environ["MC_TEST_DATABASE_URL"]
    name = f"test_usage_{uuid.uuid4().hex[:8]}"
    url = urlunsplit(urlsplit(base)._replace(path=f"/{name}"))
    admin = await asyncpg.connect(_admin_url(base))
    try:
        await admin.execute(f'CREATE DATABASE "{name}"')
        _alembic(url, "upgrade", "0250_count_each_answer_once")
        db = await asyncpg.connect(url.replace("+asyncpg", ""))
        try:
            shared = ("id, harness, model, session_id, message_uuid, input_tokens, output_tokens, "
                      "cache_read_tokens, cache_write_tokens, ts, harvested_at, source_file")
            values = "$1, 'host', 'm', 's', $2, 1, $3, 3, 4, now(), now(), '/f'"
            kept = uuid.uuid4()
            await db.execute(f"INSERT INTO model_usage_events ({shared}) VALUES ({values})", kept, "kept", 80)
            for line_uuid, out, hours in (("gone", 6, 1), ("gone", 5, 0), ("kept", 7, 0)):
                await db.execute(
                    f"INSERT INTO model_usage_events_removed ({shared}, agent_id, removed_at, reason, kept_id) "
                    f"VALUES ({values}, $4, now() + make_interval(hours => $5), 'transcript', $6)",
                    uuid.uuid4(), line_uuid, out, uuid.uuid4(), hours, kept)
            _alembic(url, "downgrade", "0249_places_renewed_at")
            rows = await db.fetch(
                "SELECT message_uuid, output_tokens, agent_id FROM model_usage_events ORDER BY 1")
            assert [tuple(r) for r in rows] == [("gone", 5, None), ("kept", 80, None)]
            _alembic(url, "upgrade", "0250_count_each_answer_once")
        finally:
            await db.close()
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.close()
