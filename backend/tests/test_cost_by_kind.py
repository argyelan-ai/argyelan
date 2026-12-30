"""What an answer cost, by kind of token (ADR-127).

Every booked answer carries its cost and the split of it (fresh, cache read,
cache written for 5 minutes, for 1 hour; the written answer is the rest), and
``models[].parts`` of the Insights overview adds up to ``list_usd``. All
numbers are invented.
"""
from __future__ import annotations

import ast
import json
import random
import re
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlmodel import select

from app.models.model_usage import ModelPrice, ModelUsageEvent, ModelUsageRemoved
from app.models.usage_read import UsageRead
from app.services import usage_count_once
from app.services.token_harvester import (
    COST_COLUMNS,
    backfill_omp_token_deltas,
    cost_columns,
    match_price,
    parse_transcript_line,
    recompute_event_costs,
    run_harvest,
)
from app.services.usage_cost_parts import READER, fill_cost_parts
from tests.test_harvest_answer_once import agent_dir, line
from tests.test_usage_overview import LOCAL_MODEL, _box_hour, _boxes, _overview, _price

UTC = timezone.utc
BERLIN = "Europe/Berlin"
NOW = datetime(2026, 12, 23, 15, 0, tzinfo=UTC)  # a Wednesday
EPOCH = datetime(2020, 1, 1, tzinfo=UTC)
SPLIT = COST_COLUMNS[1:]
OPUS = "claude-opus-5-6"
HAIKU = "claude-haiku-5-5"


def price(pattern, inp, out, cr, cw, cw1h=None, *, over=0, since=EPOCH, priority=90) -> ModelPrice:
    return ModelPrice(model_pattern=pattern, input_per_mtok=inp, output_per_mtok=out, cache_read_per_mtok=cr,
                      cache_write_per_mtok=cw, cache_write_1h_per_mtok=cw1h, prompt_over_tokens=over,
                      valid_from=since, priority=priority)


def opus(**kw) -> ModelPrice:
    return price("claude-opus-5-6*", 4.0, 20.0, 0.2, 5.0, 8.0, **kw)


def haiku_prices() -> list[ModelPrice]:
    return [price("claude-haiku-5-5*", 0.1, 0.5, 0.01, 0.125, 0.2),
            price("claude-haiku-5-5*", 0.5, 2.5, 0.05, 0.625, 1.0, over=100_000)]


def event(prices, *, model=OPUS, ts=NOW - timedelta(hours=1), inp=0, out=0, cr=0, cw=0, cw1h=0, split=True,
          harness="cli-bridge", **kw) -> ModelUsageEvent:
    """A row as the harvester books it; ``split=False``: as before 0254."""
    cost = cost_columns(match_price(model, ts, prices, inp + cr + cw), inp, out, cr, cw, cw1h)
    if not split:
        cost = {"cost_usd": cost["cost_usd"]}
    kw = {"message_uuid": uuid.uuid4().hex, "source_file": "f", "origin": "chat", **kw}
    return ModelUsageEvent(harness=harness, model=model, session_id="s", ts=ts, input_tokens=inp, output_tokens=out,
                           cache_read_tokens=cr, cache_write_tokens=cw, cache_write_1h_tokens=cw1h if split else None,
                           **cost, **kw)


def costs(row) -> dict:
    return {name: getattr(row, name) for name in COST_COLUMNS}


def transcript(uuid_="u1", mid="m1", *, creation=None, **kw) -> str:
    d = json.loads(line(uuid_, mid, model=kw.pop("model", OPUS), **kw))
    if creation is not None:
        d["message"]["usage"]["cache_creation"] = creation
    return json.dumps(d)


async def harvest(session, tmp_path, **kw):
    args = {"machine": False, "agent_base_paths": [str(tmp_path / "agents")], "boss_base_paths": [],
            "grok_log_path": str(tmp_path / "g"), "grok_sessions_path": str(tmp_path / "gs"),
            "hermes_state_db_path": str(tmp_path / "h"), "heads_root": str(tmp_path / "heads"),
            "places_root": str(tmp_path / "places"), "agent_slug_map": {}, "task_workspace_map": {}}
    return await run_harvest(session, **{**args, **kw})


async def rows(session) -> list[ModelUsageEvent]:
    session.expire_all()
    return list((await session.exec(select(ModelUsageEvent).order_by(ModelUsageEvent.message_uuid))).all())


# ── cache writes kept for one hour ────────────────────────────────────────


async def test_an_hour_in_the_cache_costs_its_own_price(session, tmp_path):
    session.add(opus())
    await session.commit()
    (agent_dir(tmp_path) / "a.jsonl").write_text(transcript(
        inp=1_000, out=2_000, cr=30_000, cw=10_000, creation={"ephemeral_1h_input_tokens": 6_000,
                                                              "ephemeral_5m_input_tokens": 4_000}) + "\n")
    await harvest(session, tmp_path)
    row = (await rows(session))[0]
    assert (row.cache_write_tokens, row.cache_write_1h_tokens) == (10_000, 6_000)
    assert row.cost_fresh_usd == pytest.approx(0.004)
    assert row.cost_cache_read_usd == pytest.approx(0.006)
    assert row.cost_cache_write_5m_usd == pytest.approx(0.020)
    assert row.cost_cache_write_1h_usd == pytest.approx(0.048)  # 8 USD, not 5
    assert row.cost_usd == pytest.approx(0.004 + 0.006 + 0.020 + 0.048 + 0.040)


@pytest.mark.parametrize("creation,want", [
    (None, 0), ({}, 0), ("x", 0), ([1], 0), ({"ephemeral_1h_input_tokens": None}, 0),
    ({"ephemeral_1h_input_tokens": -1}, 0), ({"ephemeral_1h_input_tokens": 1.5}, 0),
    ({"ephemeral_1h_input_tokens": True}, 0), ({"ephemeral_1h_input_tokens": "9"}, 0),
    ({"ephemeral_1h_input_tokens": 3}, 3), ({"ephemeral_1h_input_tokens": 99}, 5),
])
def test_a_line_that_says_nothing_sane_about_the_hour_still_counts(creation, want):
    rec = parse_transcript_line(transcript(out=1, cw=5, creation=creation))
    assert (rec["cache_write_tokens"], rec["cache_write_1h_tokens"]) == (5, want)


def test_without_an_own_price_an_hour_costs_as_much_as_five_minutes():
    p = match_price("m", NOW, [price("m", 1, 1, 1, 5.0)])
    assert cost_columns(p, 0, 0, 0, 10, 4)["cost_usd"] == pytest.approx(cost_columns(p, 0, 0, 0, 10)["cost_usd"])


async def test_a_better_line_brings_its_own_split(session, tmp_path):
    session.add(opus())
    await session.commit()
    path = agent_dir(tmp_path) / "a.jsonl"
    path.write_text(transcript("u1", out=1, cw=10) + "\n")
    await harvest(session, tmp_path)
    path.write_text(path.read_text() + transcript("u2", out=50, cw=100, creation={"ephemeral_1h_input_tokens": 100}) + "\n")
    import os

    os.utime(path, (2_000_000_000, 2_000_000_000))
    await harvest(session, tmp_path)
    (row,) = await rows(session)
    assert (row.output_tokens, row.cache_write_1h_tokens) == (50, 100)
    assert costs(row) == cost_columns(match_price(OPUS, NOW, [opus()]), 10, 50, 100, 100, 100)


# ── a price for long prompts ──────────────────────────────────────────────


@pytest.mark.parametrize("read,want", [(None, 0.1), (0, 0.1), (100_000, 0.1), (100_001, 0.5)])
def test_the_price_for_long_prompts_starts_above_its_size(read, want):
    for prices in (haiku_prices(), haiku_prices()[::-1]):
        assert match_price(HAIKU, NOW, prices, read)["input_per_mtok"] == want


def test_a_newer_price_for_every_size_wins_over_an_older_one_for_long_prompts():
    newer = price("claude-haiku-5-5*", 0.3, 1.0, 0.03, 0.3, since=EPOCH + timedelta(days=1))
    assert match_price(HAIKU, NOW, [*haiku_prices(), newer], 200_000)["input_per_mtok"] == 0.3


async def test_what_was_read_decides_the_price_of_a_booked_answer(session, tmp_path):
    """Fresh, cache read and cache written count together; written ones do not."""
    session.add_all(haiku_prices())
    await session.commit()
    (agent_dir(tmp_path) / "a.jsonl").write_text("\n".join([
        transcript("u1", "m1", model=HAIKU, inp=10_000, cr=80_000, cw=10_000, out=900_000),
        transcript("u2", "m2", model=HAIKU, inp=10_001, cr=80_000, cw=10_000, out=900_000)]) + "\n")
    await harvest(session, tmp_path)
    small, large = await rows(session)
    assert small.cost_fresh_usd == pytest.approx(0.001) and large.cost_fresh_usd == pytest.approx(0.0050005)
    assert large.cost_cache_write_5m_usd == pytest.approx(0.00625)
    booked = [costs(small), costs(large)]
    assert await recompute_event_costs(session) == 0
    assert [costs(r) for r in await rows(session)] == booked


# ── the other sources ─────────────────────────────────────────────────────


async def test_grok_hermes_and_omp_book_the_split_too(session, tmp_path):
    from tests.test_token_harvester import TestGrokHarvestIntegration, _make_hermes_db, _make_omp_line

    grok_log, grok_sessions = TestGrokHarvestIntegration()._write_grok_fixtures(tmp_path, with_task_id=False)
    _make_hermes_db(tmp_path / "state.db")
    with sqlite3.connect(tmp_path / "state.db") as db:
        now = datetime.now(UTC).timestamp()
        db.execute("INSERT INTO sessions (id, source, model, started_at, ended_at, input_tokens, output_tokens, "
                   "cache_read_tokens, cache_write_tokens) VALUES ('h1', 'cli', ?, ?, ?, 90000, 200, 90000, 7)",
                   (HAIKU, now - 60, now))
    omp = tmp_path / "agents" / "rex" / "omp-sessions" / "w" / "s.jsonl"
    omp.parent.mkdir(parents=True)
    omp.write_text(_make_omp_line(model="omp-model", input_tokens=10, cache_read=100, cache_write=5) + "\n")
    session.add_all([price("grok*", 1, 2, 0.5, 0), price("omp-model", 1, 2, 0.5, 3), *haiku_prices()])
    await session.commit()
    await harvest(session, tmp_path, machine=True, grok_log_path=str(grok_log), grok_sessions_path=str(grok_sessions),
                  hermes_state_db_path=str(tmp_path / "state.db"))
    got = {r.model.split("-")[0]: r for r in await rows(session)}
    assert set(got) == {"grok", "claude", "omp"}
    prices = [price("grok*", 1, 2, 0.5, 0), price("omp-model", 1, 2, 0.5, 3), *haiku_prices()]
    for r in got.values():
        want = cost_columns(match_price(r.model, r.ts, prices), r.input_tokens, r.output_tokens, r.cache_read_tokens,
                            r.cache_write_tokens)
        assert costs(r) == want and want["cost_usd"] > 0  # a hermes row is a session, never one long prompt
        assert r.cache_write_1h_tokens is None  # these sources do not say
    booked = {k: costs(r) for k, r in got.items()}
    assert await recompute_event_costs(session) == 0
    assert {r.model.split("-")[0]: costs(r) for r in await rows(session)} == booked


async def test_the_omp_correction_moves_the_split_with_the_cost(session, tmp_path):
    from tests.test_token_harvester import _make_omp_line

    prices = [price("omp-model", 1, 2, 0.5, 3)]
    path = tmp_path / "agents" / "rex" / "omp-sessions" / "w" / "s.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(_make_omp_line(model="omp-model", response_id="r1", input_tokens=10, output_tokens=5,
                                   cache_read=100) + "\n")
    session.add_all([*prices, event(prices, model="omp-model", inp=10, out=5, message_uuid="s:r1",
                                    source_file=str(path), harness="cli-bridge")])
    await session.commit()
    await backfill_omp_token_deltas(session, agent_base_paths=[str(tmp_path / "agents")],
                                    places_root=str(tmp_path / "p"), heads_root=str(tmp_path / "x"))
    (row,) = await rows(session)
    assert row.cache_read_tokens == 100
    assert costs(row) == cost_columns(match_price("omp-model", NOW, [price("omp-model", 1, 2, 0.5, 3)]), 10, 5, 100, 0)


async def test_a_paid_bench_run_books_the_split(session):
    from sqlmodel.ext.asyncio.session import AsyncSession

    from app.verticals.bench_studio import w1_runner
    from tests.conftest import test_engine

    plan = {"money": {"cost_kind": "api_price"}, "price": {"input_per_mtok": 2.0, "output_per_mtok": 10.0},
            "provider": "openrouter", "served_model_id": "m"}
    await w1_runner._record_usage(lambda: AsyncSession(test_engine), plan, uuid.uuid4(), uuid.uuid4(),
                                  {"tokens_in": 1000, "tokens_cache_read": 400, "tokens_out": 50})
    (row,) = await rows(session)
    assert row.cost_usd == pytest.approx(0.0025)
    assert (row.cost_fresh_usd, row.cost_cache_read_usd) == (pytest.approx(0.0012), pytest.approx(0.0008))


# ── no place writes a cost without its split ──────────────────────────────

_SQL_WRITE = re.compile(r"(?:update\s+model_usage_events\b(?!_)|insert\s+into\s+model_usage_events\b(?!_))[^;]*\bcost_usd\b",
                        re.IGNORECASE | re.DOTALL)


def lone_cost_writes(source: str) -> list[int]:
    """Lines that write ``cost_usd`` of a usage row without the four others:
    a call (``ModelUsageEvent(...)``, ``.values(...)``) with the keyword or the
    dict key, an assignment to the attribute (or ``setattr``), or plain SQL."""
    found = []
    for node in ast.walk(ast.parse(source)):
        names: set = set()
        if isinstance(node, ast.Call):
            called = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            if called in ("ModelUsageEvent", "values", "setattr"):
                names = {k.arg for k in node.keywords}
                for arg in node.args:
                    if isinstance(arg, ast.Dict):
                        names |= {k.value if isinstance(k, ast.Constant) else getattr(k, "attr", None) for k in arg.keys}
                    elif called == "setattr" and isinstance(arg, ast.Constant):
                        names.add(arg.value)
        elif isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names = {t.attr for t in targets if isinstance(t, ast.Attribute)}
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and _SQL_WRITE.search(node.value):
            if not all(name in node.value for name in SPLIT):
                names = {"cost_usd"}
        if "cost_usd" in names and not names.issuperset(SPLIT):
            found.append(node.lineno)
    return sorted(set(found))


def test_no_place_in_the_code_writes_a_cost_without_its_split():
    backend = Path(__file__).resolve().parents[1]
    # Tables of their own with a column of the same name: a group chat's rounds
    # (two lines) and the live voice's calls.
    other_tables = {"app/services/group_runner.py": 2, "app/services/voice_live_usage.py": 1}
    found = {}
    for path in sorted([*backend.glob("app/**/*.py"), *backend.glob("scripts/**/*.py")]):
        name = path.relative_to(backend).as_posix()
        lines = lone_cost_writes(path.read_text(encoding="utf-8"))
        if len(lines) > other_tables.get(name, 0):
            found[name] = lines
    assert found == {}, "use token_harvester.cost_columns: it returns the cost and its split"


@pytest.mark.parametrize("source,lone", [
    ("ModelUsageEvent(model='m', cost_usd=1.0)", True),
    ("m.ModelUsageEvent(cost_usd=1.0)", True),
    ("update(T).values(cost_usd=1.0)", True),
    ("update(T).values({'cost_usd': 1.0})", True),
    ("update(T).values({T.cost_usd: 1.0})", True),
    ("row.cost_usd = 1.0", True),
    ("setattr(row, 'cost_usd', 1.0)", True),
    ("text('UPDATE model_usage_events SET cost_usd = 1')", True),
    ("ModelUsageEvent(model='m', **cost)", False),
    ("ModelUsageEvent(cost_usd=1, cost_fresh_usd=1, cost_cache_read_usd=0, cost_cache_write_5m_usd=0, "
     "cost_cache_write_1h_usd=0)", False),
    ("text('SELECT cost_usd FROM model_usage_events')", False),
])
def test_the_search_finds_every_way_to_write_a_cost(source, lone):
    assert bool(lone_cost_writes(source)) is lone


# ── recompute, cleanup ────────────────────────────────────────────────────


async def test_recompute_writes_cost_and_split_together(session):
    p = opus()
    session.add_all([p, event([p], inp=10, out=20, cr=30, cw=40, cw1h=15, message_uuid="a"),
                     event([p], inp=10, out=20, split=False, message_uuid="b"),
                     event([], model="gone", inp=7, message_uuid="c")])
    await session.commit()
    gone = (await rows(session))[2]
    for name in COST_COLUMNS:  # priced once, the price row is gone today
        setattr(gone, name, 0.5)
    await session.refresh(p)
    p.input_per_mtok, p.cache_write_1h_per_mtok = 40.0, 80.0
    await session.commit()
    assert await recompute_event_costs(session) == 2
    a, b, c = await rows(session)
    new = match_price(OPUS, NOW, [price("*", 40.0, 20.0, 0.2, 5.0, 80.0)])
    assert costs(a) == cost_columns(new, 10, 20, 30, 40, 15)
    assert costs(b) == cost_columns(new, 10, 20, 0, 0)
    assert costs(c) == {"cost_usd": 0.5, **dict.fromkeys(SPLIT)}  # the amount stays, nobody knows its split
    assert await recompute_event_costs(session) == 0


async def test_the_cleanup_copies_the_new_columns(session):
    p = opus()
    at = NOW - timedelta(hours=1)
    session.add_all([p, event([p], ts=at, inp=10, out=5, cw=9, cw1h=4, message_uuid="a"),
                     event([p], ts=at + timedelta(seconds=2), inp=10, out=80, cw=9, cw1h=4, message_uuid="b")])
    await session.commit()
    want = (await rows(session))[0].model_dump(include={"cache_write_1h_tokens", *COST_COLUMNS})
    assert await usage_count_once.apply_plan(
        session, usage_count_once.make_plan(await usage_count_once.load_rows(session), {})) == 1
    copy = (await session.exec(select(ModelUsageRemoved))).one()
    assert copy.model_dump(include=set(want)) == want and want["cost_cache_write_1h_usd"] > 0
    usage = {c.name for c in ModelUsageEvent.__table__.columns}
    assert usage <= {c.name for c in ModelUsageRemoved.__table__.columns}


# ── filling in the split of the rows booked before ────────────────────────


async def test_filling_in_the_split_never_changes_a_cost(session):
    prices = [opus(), *haiku_prices(), price("free", 0, 0, 0, 0)]
    at = NOW - timedelta(days=3)
    base_only = [prices[1]]
    session.add_all([
        *prices,
        event(prices, inp=10, out=20, cr=30, cw=40, ts=at, split=False, message_uuid="a"),
        event([opus(since=EPOCH)], inp=10, ts=at, split=False, message_uuid="b"),
        event([price("claude-opus*", 5, 25, 0.5, 6)], inp=10, out=20, ts=at, split=False, message_uuid="c"),  # old price
        event([], model="unpriced", inp=10, ts=at, split=False, message_uuid="d"),
        event([price("gone", 1, 1, 1, 1)], model="gone", inp=10, ts=at, split=False, message_uuid="e"),
        event(prices, model="free", inp=10, ts=at, split=False, message_uuid="f"),
        # a long prompt, booked when there was one price for every size
        event(base_only, model=HAIKU, inp=200_000, out=9, ts=at, split=False, message_uuid="g"),
    ])
    await session.commit()
    before = {r.message_uuid: r.cost_usd for r in await rows(session)}
    assert await fill_cost_parts(session, batch=2) == 4
    after = await rows(session)
    assert {r.message_uuid: r.cost_usd for r in after} == before
    assert {r.message_uuid for r in after if r.cost_fresh_usd is not None} == {"a", "b", "f", "g"}
    assert all(r.cache_write_1h_tokens is None for r in after)  # still not known
    a, g = after[0], after[6]
    assert (a.cost_cache_write_5m_usd, a.cost_cache_write_1h_usd) == (pytest.approx(40 * 5 / 1e6), 0.0)
    assert g.cost_fresh_usd == pytest.approx(0.02)
    for r in after:
        filled = [getattr(r, name) is not None for name in SPLIT]
        assert all(filled) or not any(filled)
    assert await fill_cost_parts(session) == 0


async def test_filling_goes_piece_by_piece_newest_first_and_on_after_a_stop(session, monkeypatch):
    p = opus()
    session.add(p)
    for i in range(6):  # 0 newest; 2 and 3 share their time and stay together
        session.add(event([p], inp=1, ts=NOW - timedelta(hours=[0, 1, 2, 2, 4, 5][i]), split=False, message_uuid=f"r{i}"))
    await session.commit()

    async def done():
        return [r.message_uuid for r in await rows(session) if r.cost_fresh_usd is not None]

    assert await fill_cost_parts(session, batch=3, batches=1) == 4
    assert await done() == ["r0", "r1", "r2", "r3"]

    # Stopped before the commit: neither the rows nor the mark have moved.
    real = session.commit

    async def cut():
        raise RuntimeError("stopped")

    monkeypatch.setattr(session, "commit", cut)
    with pytest.raises(RuntimeError):
        await fill_cost_parts(session)
    await session.rollback()
    monkeypatch.setattr(session, "commit", real)
    assert await done() == ["r0", "r1", "r2", "r3"]
    assert await fill_cost_parts(session) == 2
    assert len(await done()) == 6


async def test_fill_cost_parts_keeps_a_concurrent_fresh_or_cost_change(session, monkeypatch):
    """Either guard condition protects the row if it changed after the split
    was computed: a new cost_fresh_usd or a changed cost_usd is not overwritten."""
    from sqlalchemy import update

    p = opus()
    fresh = event([p], inp=10, ts=NOW - timedelta(hours=1), split=False, message_uuid="guard-fresh")
    cost = event([p], inp=10, ts=NOW - timedelta(hours=2), split=False, message_uuid="guard-cost")
    session.add_all([p, fresh, cost])
    await session.commit()
    old_cost = cost.cost_usd
    real_exec = session.exec
    mutated = False

    async def spy(stmt, *a, **kw):
        nonlocal mutated
        result = await real_exec(stmt, *a, **kw)
        if not mutated and len(getattr(stmt, "column_descriptions", [])) > 5:
            mutated = True
            conn = await session.connection()
            await conn.execute(update(ModelUsageEvent).where(ModelUsageEvent.id == fresh.id)
                               .values(cost_fresh_usd=99.0))
            await conn.execute(update(ModelUsageEvent).where(ModelUsageEvent.id == cost.id)
                               .values(cost_usd=old_cost + 1.0))
        return result

    monkeypatch.setattr(session, "exec", spy)
    await fill_cost_parts(session)
    got = {r.message_uuid: r for r in await rows(session)}
    assert got["guard-fresh"].cost_fresh_usd == pytest.approx(99.0)
    assert got["guard-fresh"].cost_cache_write_5m_usd is None
    assert got["guard-cost"].cost_usd == pytest.approx(old_cost + 1.0)
    assert got["guard-cost"].cost_fresh_usd is None


async def test_a_row_that_does_not_add_up_is_looked_at_once(session, monkeypatch):
    from app.services import usage_cost_parts

    session.add_all([opus(), event([price("claude*", 9, 9, 9, 9)], inp=10, split=False)])
    await session.commit()
    await fill_cost_parts(session)
    monkeypatch.setattr(usage_cost_parts, "split_of_booked_cost", lambda *a: pytest.fail("looked at again"))
    await fill_cost_parts(session)
    assert (await session.get(UsageRead, READER)).measured_at is not None


async def test_the_harvest_fills_the_split(session, tmp_path):
    session.add_all([opus(), event([opus()], inp=10, split=False)])
    await session.commit()
    (tmp_path / "agents").mkdir()
    await harvest(session, tmp_path)
    assert (await rows(session))[0].cost_fresh_usd == pytest.approx(0.00004)


# ── models[].parts ────────────────────────────────────────────────────────


def parts_of(ov: dict, model: str = OPUS) -> dict | None:
    m = next(m for m in ov["models"] if m["model"] == model)
    return {p["kind"]: p for p in m["parts"]} if "parts" in m else None


def check_sums(ov: dict) -> None:
    """The parts are list_usd to the last digit of the answer."""
    for m in ov["models"]:
        if "parts" not in m:
            continue
        known = [p["list_usd"] for p in m["parts"] if p["list_usd"] is not None]
        assert (m["list_usd"] is None) == (not known), m
        assert round(sum(known), 6) == (m["list_usd"] or 0), m
        assert all(p["tokens"] > 0 for p in m["parts"]) and all(v >= 0 for v in known), m
        written = sum(p["tokens"] for p in m["parts"] if p["kind"] == "answer")
        assert written == m["tokens"], m


async def test_every_kind_has_its_tokens_its_price_and_its_money(session):
    p = opus()
    session.add_all([p, event([p], inp=1_000_000, out=100_000, cr=10_000_000, cw=300_000, cw1h=200_000),
                     event([p], out=50_000, ts=NOW - timedelta(days=1))])
    await session.commit()
    ov = await _overview(session, now=NOW, tz=BERLIN)
    m = ov["models"][0]
    assert m["list_usd"] == 11.1
    assert m["parts"] == [
        {"kind": "answer", "tokens": 150_000, "usd_per_million": 20.0, "list_usd": 3.0},
        {"kind": "fresh", "tokens": 1_000_000, "usd_per_million": 4.0, "list_usd": 4.0},
        {"kind": "cache_read", "tokens": 10_000_000, "usd_per_million": 0.2, "list_usd": 2.0},
        {"kind": "cache_write_1h", "tokens": 200_000, "usd_per_million": 8.0, "list_usd": 1.6},
        {"kind": "cache_write_5m", "tokens": 100_000, "usd_per_million": 5.0, "list_usd": 0.5},
    ]


async def test_a_price_change_in_the_week_shows_no_price_but_the_right_sum(session):
    """Tuesday midnight in Berlin; never an average."""
    change = datetime(2026, 12, 21, 23, 0, tzinfo=UTC)
    prices = [opus(), price("claude-opus-5-6*", 2.0, 20.0, 0.2, 5.0, 8.0, since=change)]
    session.add_all([*prices, event(prices, inp=1_000_000, out=1_000_000, ts=change - timedelta(minutes=1)),
                     event(prices, inp=1_000_000, out=1_000_000, ts=change)])
    await session.commit()
    ov = await _overview(session, now=NOW, tz=BERLIN)
    parts = parts_of(ov)
    assert parts["fresh"] == {"kind": "fresh", "tokens": 2_000_000, "usd_per_million": None, "list_usd": 6.0}
    assert parts["answer"]["usd_per_million"] == 20.0
    assert ov["models"][0]["list_usd"] == 46.0 and ov["weeks"][-1]["cloud"]["list_usd"] == 46.0
    check_sums(ov)


async def test_one_priced_row_without_a_split_hides_the_parts_of_its_model_only(session):
    p = opus()
    session.add_all([event([p], inp=10, out=10), event([p], inp=10, out=10, split=False),
                     event(haiku_prices(), model=HAIKU, out=10),
                     event([p], model=OPUS, inp=10, ts=NOW - timedelta(days=30), split=False)])
    await session.commit()
    ov = await _overview(session, now=NOW, tz=BERLIN)
    assert parts_of(ov) is None and "answer" in parts_of(ov, HAIKU)


async def test_a_split_missing_before_this_week_hides_nothing(session):
    p = opus()
    session.add_all([event([p], out=10), event([p], out=10, ts=NOW - timedelta(days=9), split=False)])
    await session.commit()
    assert parts_of(await _overview(session, now=NOW, tz=BERLIN))["answer"]["tokens"] == 10


async def test_without_a_price_the_parts_have_tokens_and_no_money(session):
    session.add_all([event([], model="new", inp=10, out=5), event([opus()], out=1_000_000), event([], out=1_000_000)])
    await session.commit()
    ov = await _overview(session, now=NOW, tz=BERLIN)
    assert parts_of(ov, "new") == {
        "answer": {"kind": "answer", "tokens": 5, "usd_per_million": None, "list_usd": None},
        "fresh": {"kind": "fresh", "tokens": 10, "usd_per_million": None, "list_usd": None}}
    # part of it priced: the known money, and no one price for all of it
    assert parts_of(ov)["answer"] == {"kind": "answer", "tokens": 2_000_000, "usd_per_million": None, "list_usd": 20.0}


async def test_box_traffic_and_the_chats_on_it_share_the_parts(session):
    now = NOW
    host = await _boxes(session, first_seen=now - timedelta(days=3))
    at = now - timedelta(hours=2)
    _price(session, LOCAL_MODEL, inp=1.0, out=2.0, cache_read=0.1)
    prices = [price(LOCAL_MODEL, 1.0, 2.0, 0.1, 0.0)]
    _box_hour(session, host, at, prompt=3_000_000, cached=2_000_000, generated=500_000)
    # 100,000 of what the chat read were written to the cache: the box counts them as read
    session.add(event(prices, model=LOCAL_MODEL, ts=at + timedelta(minutes=5), inp=300_000, cw=100_000, cr=1_000_000,
                      out=100_000, box_host_id=host, locality="local"))
    await session.commit()
    ov = await _overview(session, "machine", now=now, tz=BERLIN)
    parts = parts_of(ov, LOCAL_MODEL)
    assert {k: (p["tokens"], p["usd_per_million"], p["list_usd"]) for k, p in parts.items()} == {
        "answer": (500_000, 2.0, 1.0), "fresh": (900_000, 1.0, 0.9), "cache_read": (2_000_000, 0.1, 0.2),
        "cache_write_5m": (100_000, 0.0, 0.0)}
    check_sums(ov)


async def test_a_box_that_never_counted_its_cache_has_no_parts(session):
    host = await _boxes(session, first_seen=NOW - timedelta(days=3))
    _price(session, LOCAL_MODEL, inp=1.0, out=2.0)
    _box_hour(session, host, NOW - timedelta(hours=2), prompt=1_000, cached=0, generated=10)
    await session.commit()
    assert parts_of(await _overview(session, "machine", now=NOW, tz=BERLIN), LOCAL_MODEL) is None


@pytest.mark.parametrize("seed", range(6))
async def test_the_parts_add_up_for_every_model_and_week(session, seed):
    """Random answers over six weeks with a price change in each, counted with
    ``now`` in every one of them; the money by hand from the price table."""
    rnd = random.Random(seed)
    models = {OPUS: (4.0, 20.0, 0.2, 5.0, 8.0), "claude-sonnet-5-6": (2.0, 10.0, 0.1, 2.5, 4.0),
              HAIKU: (0.1, 0.5, 0.01, 0.125, 0.2)}
    prices = haiku_prices()
    for name, p in models.items():
        prices += [price(name, *[v * f for v in p], since=NOW - timedelta(days=d, hours=7)) for d, f in
                   ((60, 1), (24, 1.37), (10, 0.7), (2, 1.1))]
    session.add_all(prices)
    booked = []
    for _ in range(300):
        model = rnd.choice([*models, "no-price"])
        cw = rnd.choice([0, rnd.randint(0, 60_000)])
        booked.append(event(prices, model=model, ts=NOW - timedelta(minutes=rnd.randint(1, 60 * 24 * 41)),
                            inp=rnd.randint(0, 3_000), out=rnd.choice([0, 1, rnd.randint(0, 9_000)]),
                            cr=rnd.randint(0, 200_000), cw=cw, cw1h=rnd.randint(0, cw)))
    session.add_all(booked)
    await session.commit()
    for back in range(6):
        now = NOW - timedelta(weeks=back)
        ov = await _overview(session, now=now, tz=BERLIN)
        assert ov["models"] and all("parts" in m for m in ov["models"])
        check_sums(ov)
        monday = datetime(2026, 12, 20, 23, 0, tzinfo=UTC) - timedelta(weeks=back)  # midnight in Berlin
        for m in ov["models"]:
            mine = [r for r in booked if r.model == m["model"] and monday <= r.ts.replace(tzinfo=UTC) <= now]
            kinds = {p["kind"]: p for p in m["parts"]}
            assert kinds.get("cache_write_1h", {"tokens": 0})["tokens"] == sum(r.cache_write_1h_tokens for r in mine)
            assert kinds.get("fresh", {"tokens": 0})["tokens"] == sum(r.input_tokens for r in mine)
            by_hand = 0.0
            for r in mine:
                p = match_price(r.model, r.ts, prices, r.input_tokens + r.cache_read_tokens + r.cache_write_tokens)
                by_hand += p["cache_write_1h_per_mtok"] * r.cache_write_1h_tokens / 1e6 if p else 0.0
            assert (kinds.get("cache_write_1h", {}).get("list_usd") or 0.0) == pytest.approx(by_hand, abs=6e-6)


# ── the price table's API ─────────────────────────────────────────────────


async def test_the_price_api_reads_and_writes_the_two_fields(auth_client):
    url = "/api/v1/model-prices"
    body = {"model_pattern": "m", "valid_from": "2026-12-01T00:00:00Z"}
    plain = (await auth_client.post(url, json=body)).json()
    assert (plain["cache_write_1h_per_mtok"], plain["prompt_over_tokens"]) == (None, 0)
    full = await auth_client.post(url, json={**body, "cache_write_1h_per_mtok": 8.0, "prompt_over_tokens": 100_000})
    assert full.status_code == 201
    one = f"{url}/{full.json()['id']}"
    assert (await auth_client.patch(one, json={"note": "n"})).json()["cache_write_1h_per_mtok"] == 8.0
    got = (await auth_client.patch(one, json={"cache_write_1h_per_mtok": None, "prompt_over_tokens": 5})).json()
    assert (got["cache_write_1h_per_mtok"], got["prompt_over_tokens"], got["note"]) == (None, 5, "n")
    for bad in ({"cache_write_1h_per_mtok": -0.1}, {"prompt_over_tokens": -1}, {"prompt_over_tokens": 2**31},
                {"prompt_over_tokens": 1.5}):
        assert (await auth_client.post(url, json={**body, **bad})).status_code == 422, bad
        assert (await auth_client.patch(one, json=bad)).status_code == 422, bad
    assert [p["prompt_over_tokens"] for p in (await auth_client.get(url)).json()] == [0, 5]
