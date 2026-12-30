"""Cleanup of rows booked per transcript line (scripts/count_answers_once.py).

Same line shapes as the real transcripts; all content is synthetic. Runs on
SQLite; the tests at the end need Postgres.
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.model_usage import (
    ModelPrice,
    ModelUsageEvent,
    ModelUsageHarvestState,
    ModelUsageRemoved,
)
from app.services import usage_count_once as cleanup
from app.services.token_harvester import recompute_event_costs, run_harvest
from tests.conftest import test_engine
from tests.test_harvest_answer_once import agent_dir, line

T0 = datetime(2026, 6, 1, 10, tzinfo=timezone.utc)


def iso(seconds: float) -> str:
    return (T0 + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


def booked(uuid_, *, out, at=0.0, file="/gone/a.jsonl", inp=10, cr=100, cw=5, harness="cli-bridge",
           model="claude-sonnet-4-6", cost=1.0):
    """A row as the harvester wrote it before: one per line, no message_id."""
    return ModelUsageEvent(
        id=uuid.uuid4(), harness=harness, model=model, provider="anthropic", session_id="s1",
        message_uuid=uuid_, input_tokens=inp, output_tokens=out, cache_read_tokens=cr,
        cache_write_tokens=cw, cost_usd=cost, ts=T0 + timedelta(seconds=at), source_file=file,
        harvested_at=T0,
    )


async def seed(session, *rows):
    session.add(ModelPrice(
        id=uuid.uuid4(), model_pattern="claude-sonnet-4-*", input_per_mtok=3.0, output_per_mtok=15.0,
        cache_read_per_mtok=0.3, cache_write_per_mtok=3.75, priority=80,
        valid_from=datetime(2020, 1, 1, tzinfo=timezone.utc)))
    for row in rows:
        session.add(row)
    await session.commit()


async def run(session) -> tuple[int, int, int]:
    """(rows removed, keys filled in, costs changed)"""
    keys = cleanup.read_answer_keys(await cleanup.transcript_paths(session))
    plan = cleanup.make_plan(await cleanup.load_rows(session), keys)
    filled = sum(a.needs_key for a in plan.answers)
    removed = await cleanup.apply_plan(session, plan)
    return removed, filled, await recompute_event_costs(session)


async def state(session) -> dict[str, tuple]:
    session.expire_all()
    return {
        r.message_uuid: (r.output_tokens, r.message_id, r.cost_usd)
        for r in (await session.exec(select(ModelUsageEvent))).all()
    }


async def removed_uuids(session) -> set[str]:
    return set((await session.exec(select(ModelUsageRemoved.message_uuid))).all())


@pytest.mark.asyncio
async def test_with_transcript_the_answer_key_decides_and_a_second_run_changes_nothing(session, tmp_path):
    f = agent_dir(tmp_path) / "a.jsonl"
    # m1 took longer than the window; m2 has the numbers of m1 but is another answer.
    f.write_text("\n".join([
        line("u1", "m1", out=5, ts=iso(0)), line("u2", "m1", out=80, ts=iso(900)),
        line("u3", "m2", out=80, rid="req_2", ts=iso(901)), line("u4", None, out=7, with_id=False, ts=iso(902)),
        line("u5", None, out=7, with_id=False, ts=iso(903)),
    ]) + "\n")
    p = str(f)
    await seed(session, booked("u1", out=5, file=p), booked("u2", out=80, at=900, file=p),
               booked("u3", out=80, at=901, file=p), booked("u4", out=7, at=902, file=p),
               booked("u5", out=7, at=903, file=p))
    assert (await run(session))[:2] == (1, 2)
    after = await state(session)
    assert {u: v[:2] for u, v in after.items()} == {
        "u2": (80, "m1|req_1"), "u3": (80, "m2|req_2"), "u4": (7, None), "u5": (7, None)}
    assert await run(session) == (0, 0, 0)
    assert await state(session) == after


@pytest.mark.asyncio
async def test_without_transcript_the_window_decides(session):
    await seed(
        session,
        booked("a1", out=5), booked("a2", out=80, at=2), booked("a3", out=80, at=500),  # one answer
        booked("b1", out=80, at=1101),                  # same numbers, more than 600 s later
        # each differs from the answer above in one thing only
        booked("c1", out=80, at=3, inp=11), booked("c2", out=80, at=3, cr=101),
        booked("c3", out=80, at=3, cw=6), booked("c4", out=80, at=3, model="claude-sonnet-4-5"),
        booked("d1", out=80, at=3, file="/gone/b.jsonl"),  # other file
        booked("e1", out=80, at=3, harness="grok"), booked("e2", out=80, at=4, harness="grok"),
        # a provider that reports nothing: no evidence, so no merge
        booked("s1", out=0, model="<synthetic>"), booked("s2", out=0, at=1, model="<synthetic>"),
        booked("z1", out=0, inp=0, cr=0, cw=0), booked("z2", out=0, at=1, inp=0, cr=0, cw=0),
    )
    assert (await run(session))[0] == 2
    assert set(await state(session)) == {
        "a3", "b1", "c1", "c2", "c3", "c4", "d1", "e1", "e2", "s1", "s2", "z1", "z2"}
    assert await removed_uuids(session) == {"a1", "a2"}
    assert await run(session) == (0, 0, 0)


@pytest.mark.asyncio
async def test_the_removed_row_is_a_full_copy(session):
    await seed(session, booked("a1", out=5, cost=0.5), booked("a2", out=80, at=2))
    before = (await session.exec(select(ModelUsageEvent).where(ModelUsageEvent.message_uuid == "a1"))).one()
    want = {c.name: getattr(before, c.name) for c in ModelUsageEvent.__table__.columns}
    await run(session)
    copy = (await session.exec(select(ModelUsageRemoved))).one()
    got = {name: getattr(copy, name) for name in want}
    for name in ("ts", "harvested_at"):
        want[name], got[name] = (cleanup.ensure_aware(d[name]) for d in (want, got))
    assert got == want
    kept = (await session.exec(select(ModelUsageEvent))).one()
    assert (copy.reason, copy.kept_id) == ("window", kept.id)


@pytest.mark.asyncio
async def test_stopped_half_way_then_run_again(session, monkeypatch):
    """The second batch dies between copy and delete: the first stays done,
    the second leaves no trace, the next run finishes the job."""
    await seed(session, *[booked(f"{n}{i}", out=i, at=i, inp=100 + k)
                          for k, n in enumerate("abc") for i in range(3)])
    monkeypatch.setattr(cleanup, "_WRITE_BATCH", 3)
    real, calls = cleanup.delete, []

    def dies(table):
        calls.append(table)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return real(table)

    monkeypatch.setattr(cleanup, "delete", dies)
    with pytest.raises(KeyboardInterrupt):
        await run(session)
    assert len(await state(session)) == 7 and len(await removed_uuids(session)) == 2

    monkeypatch.setattr(cleanup, "delete", real)
    assert (await run(session))[0] == 4
    assert set(await state(session)) == {"a2", "b2", "c2"}
    assert len(await removed_uuids(session)) == 6
    assert await run(session) == (0, 0, 0)


@pytest.mark.asyncio
async def test_a_row_that_changed_since_the_plan_stops_the_run(session):
    a2 = booked("a2", out=80, at=2)
    await seed(session, booked("a1", out=5), a2)
    plan = cleanup.make_plan(await cleanup.load_rows(session), {})
    a2.output_tokens = 90
    session.add(a2)
    await session.commit()
    with pytest.raises(cleanup.CleanupMismatch):
        await cleanup.apply_plan(session, plan)
    assert len(await state(session)) == 2 and not await removed_uuids(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("gone", ["a1", "a2"])
async def test_a_row_gone_since_the_plan_stops_the_run(session, gone):
    """a2 is the row that stays: without it the answer would be lost whole."""
    rows = {"a1": booked("a1", out=5), "a2": booked("a2", out=80, at=2)}
    await seed(session, *rows.values())
    plan = cleanup.make_plan(await cleanup.load_rows(session), {})
    await session.delete(rows.pop(gone))
    await session.commit()
    with pytest.raises(cleanup.CleanupMismatch):
        await cleanup.apply_plan(session, plan)
    assert set(await state(session)) == set(rows) and not await removed_uuids(session)


@pytest.mark.asyncio
async def test_saved_and_deleted_must_match_before_the_commit(session, monkeypatch):
    """A delete that reaches fewer rows than were copied: nothing is written."""
    await seed(session, booked("a1", out=5), booked("a2", out=80, at=2))
    real = cleanup.delete
    monkeypatch.setattr(cleanup, "delete", lambda table: real(table).where(table.c.message_uuid == "nobody"))
    with pytest.raises(cleanup.CleanupMismatch, match="1 saved, 0 deleted"):
        await run(session)
    assert set(await state(session)) == {"a1", "a2"} and not await removed_uuids(session)


@pytest.mark.asyncio
async def test_recompute_reaches_every_batch_and_respects_the_start(session):
    await seed(session, *[booked(f"r{i}", out=80, at=i, cost=9.0) for i in range(5)])
    right = pytest.approx((10 * 3 + 80 * 15 + 100 * 0.3 + 5 * 3.75) / 1e6)
    assert await recompute_event_costs(session, T0 + timedelta(seconds=3), batch=1) == 2
    assert {u: v[2] for u, v in (await state(session)).items()} == {
        "r0": 9.0, "r1": 9.0, "r2": 9.0, "r3": right, "r4": right}
    assert await recompute_event_costs(session, batch=2) == 3
    assert [v[2] for v in (await state(session)).values()] == [right] * 5


@pytest.mark.asyncio
@pytest.mark.parametrize("transcript_seen_by_cleanup", [True, False])
async def test_reading_everything_again_after_the_cleanup_adds_nothing(
    session, tmp_path, transcript_seen_by_cleanup
):
    """Read position back to 0, harvester twice. Also when the transcript was
    away during the cleanup and comes back (a folder not mounted): there the
    kept rows have no key, and the two answers of the window were merged."""
    f = agent_dir(tmp_path) / "a.jsonl"
    f.write_text("\n".join([
        line("u1", "m1", out=5, ts=iso(0)), line("u2", "m1", out=80, ts=iso(2)),
        line("u3", "m2", out=9, rid="req_2", ts=iso(5)), line("u4", "m2", out=9, rid="req_2", ts=iso(6)),
    ]) + "\n")
    path = str(f) if transcript_seen_by_cleanup else "/gone/a.jsonl"
    await seed(session, *[booked(u, out=o, at=t, file=path)
                          for u, o, t in [("u1", 5, 0), ("u2", 80, 2), ("u3", 9, 5), ("u4", 9, 6)]])
    await run(session)
    want = {u: (v[0], v[2]) for u, v in (await state(session)).items()}
    assert set(want) == ({"u2", "u4"} if transcript_seen_by_cleanup else {"u2"})
    for _ in range(2):
        for st in (await session.exec(select(ModelUsageHarvestState))).all():
            await session.delete(st)
        await session.commit()
        await run_harvest(session, agent_base_paths=[str(tmp_path / "agents")], boss_base_paths=[],
                          agent_slug_map={}, task_workspace_map={})
        assert {u: (v[0], v[2]) for u, v in (await state(session)).items()} == want


@pytest.mark.asyncio
async def test_weekly_table_shows_both_steps(session):
    await seed(session, booked("a1", out=80, cost=9.0), booked("a2", out=80, at=2, cost=9.0),
               booked("g1", out=1, model="nobody-priced-this", harness="grok", cost=0.0))
    plan = cleanup.make_plan(await cleanup.load_rows(session), {})
    (week,) = cleanup.weekly(plan, await cleanup.load_prices(session))
    assert (week.rows, week.answers, week.unpriced) == (3, 2, 1)
    assert (week.usd_booked, week.usd_once) == (18.0, 9.0)
    assert week.usd_priced == pytest.approx((10 * 3 + 80 * 15 + 100 * 0.3 + 5 * 3.75) / 1e6)


@pytest.mark.asyncio
async def test_weekly_prices_one_hour_cache_tokens_at_the_one_hour_rate(session):
    p = ModelPrice(
        id=uuid.uuid4(), model_pattern="claude-sonnet-4-*", input_per_mtok=3.0,
        output_per_mtok=15.0, cache_read_per_mtok=0.3, cache_write_per_mtok=3.75,
        cache_write_1h_per_mtok=10.0, priority=80,
        valid_from=datetime(2020, 1, 1, tzinfo=timezone.utc),
    )
    row = booked("h1", out=10, inp=10, cr=0, cw=100, cost=1.0)
    row.cache_write_1h_tokens = 60
    session.add_all([p, row])
    await session.commit()
    plan = cleanup.make_plan(await cleanup.load_rows(session), {})
    (week,) = cleanup.weekly(plan, await cleanup.load_prices(session))
    expected = (10 * 3.0 + 10 * 15.0 + 40 * 3.75 + 60 * 10.0) / 1_000_000
    assert week.usd_priced == pytest.approx(expected)
    assert expected > (10 * 3.0 + 10 * 15.0 + 100 * 3.75) / 1_000_000


def test_apply_needs_a_confirmed_backup(monkeypatch, capsys):
    from scripts import count_answers_once

    monkeypatch.setattr("sys.argv", ["count_answers_once", "--apply"])
    with pytest.raises(SystemExit):
        count_answers_once.main()
    assert "backup" in capsys.readouterr().err


@pytest.mark.postgres
@pytest.mark.asyncio
async def test_postgres_cleanup_keeps_one_row_and_repeats_without_change(session, tmp_path):
    await test_with_transcript_the_answer_key_decides_and_a_second_run_changes_nothing(session, tmp_path)


@pytest.mark.postgres
@pytest.mark.asyncio
async def test_two_harvests_at_once_book_each_answer_once(session, tmp_path):
    """Two real transactions read the same answers, one of them only the
    unfinished lines: one row each, with the finished numbers."""
    for run_, out in (("early", 5), ("late", 80)):
        agent_dir(tmp_path / run_).joinpath("a.jsonl").write_text("".join(
            line(f"{run_}{i}", f"m{i}", out=out, rid=f"r{i}") + "\n" for i in range(30)))

    async def harvest(run_):
        async with AsyncSession(test_engine, expire_on_commit=False) as s:
            return await run_harvest(s, agent_base_paths=[str(tmp_path / run_ / "agents")],
                                     boss_base_paths=[], agent_slug_map={}, task_workspace_map={})

    for stats in await asyncio.gather(harvest("early"), harvest("late")):
        assert stats["source_errors"] == 0
    rows = (await session.exec(select(ModelUsageEvent))).all()
    assert len(rows) == 30 and {r.output_tokens for r in rows} == {80}
