"""Backfill from Claude/omp transcripts (ADR-125/127); all data invented.

Covers: dry run equals apply to the cent, duplicate answers across files in
both orders, removed answers never return, one-hour split completion, both
cache-write kinds, unpriced models, mid-week price change, timezone week
boundary, --since, right rows and metadata untouched, outside/terminal split,
broken/unreadable files, missing attribution, omp cache-read repair, backup
check, advisory lock, idempotent apply and uncertainty notes.
"""
from __future__ import annotations

import gzip
import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from app.models.model_usage import (
    ModelPrice,
    ModelUsageEvent,
    ModelUsageHarvestState,
    ModelUsageRemoved,
)
from app.services import usage_backfill
from app.services.token_harvester import (
    COST_COLUMNS,
    cost_columns,
    match_price,
    message_key,
    request_tokens,
    run_harvest,
)
from sqlalchemy import delete
from sqlmodel import select

from tests.test_harvest_answer_once import line
from tests.test_token_harvester import _make_omp_line

OPUS = "claude-sonnet-4-6"
OMP_MODEL = "Qwen/Qwen3.6-35B-A3B-FP8"
CWD = "/work/mission-control"
T0 = datetime(2026, 12, 22, 10, 0, tzinfo=UTC)


def cline(uuid_: str, mid: str, *, out: int, ts: str, inp: int = 10, cr: int = 100,
          cw: int = 5_000, one_hour: int | None = None, model: str = OPUS,
          rid: str = "req_1") -> str:
    d = json.loads(line(uuid_, mid, out=out, inp=inp, cr=cr, cw=cw, ts=ts, model=model, rid=rid))
    if one_hour is not None:
        d["message"]["usage"]["cache_creation"] = {
            "ephemeral_1h_input_tokens": one_hour,
            "ephemeral_5m_input_tokens": cw - one_hour,
        }
    return json.dumps(d)


def dump_sql(*, usage_rows: int | None = 0) -> str:
    block = ""
    if usage_rows is not None:
        block = (
            "COPY public.model_usage_events (id) FROM stdin;\n"
            + "".join(f"{i}\t\n" for i in range(usage_rows))
            + "\\.\n"
        )
    return (
        "-- PostgreSQL database dump\n"
        + block
        + "-- PostgreSQL database dump complete\n"
    )


def make_backup(tmp_path: Path, *, age: float = 0, content: str | None = None) -> Path:
    p = tmp_path / "dump.sql.gz"
    data = content if content is not None else dump_sql()
    with gzip.open(p, "wt") as fh:
        fh.write(data)
    now = datetime.now(UTC).timestamp()
    os.utime(p, (now - age, now - age))
    return p


def price(pattern: str, inp: float, out: float, cr: float, cw: float, cw1h: float | None = None,
          *, since: datetime = datetime(2020, 1, 1, tzinfo=UTC), priority: int = 80) -> ModelPrice:
    return ModelPrice(
        id=uuid.uuid4(), model_pattern=pattern, input_per_mtok=inp, output_per_mtok=out,
        cache_read_per_mtok=cr, cache_write_per_mtok=cw, cache_write_1h_per_mtok=cw1h,
        priority=priority, valid_from=since, currency="USD",
    )


def row_cost(prices: list[ModelPrice], model: str, ts: datetime, inp: int, out: int,
             cr: int, cw: int, one: int | None) -> dict:
    return cost_columns(
        match_price(model, ts, prices, request_tokens("claude", inp, cr, cw)),
        inp, out, cr, cw, one,
    )


@pytest.mark.asyncio
async def test_dry_run_apply_and_second_run_are_the_same_and_idempotent(
    session, tmp_path, make_agent, make_board, make_task,
):
    agent = await make_agent(name="Rex")
    board = await make_board()
    task = await make_task(board.id, workspace_path=CWD)
    old_p = price("claude-sonnet-4-*", 3.0, 15.0, 0.3, 3.75, 10.0)
    new_p = price("claude-sonnet-4-*", 3.0, 30.0, 0.3, 3.75, 10.0,
                  since=datetime(2026, 12, 24, tzinfo=UTC), priority=80)
    omp_p = price(OMP_MODEL, 0.6, 2.2, 0.06, 0.12)
    prices = [old_p, new_p, omp_p]
    session.add_all(prices)

    agents = tmp_path / "agents"
    claude_dir = agents / "rex" / "claude-config" / "projects" / "proj"
    claude_dir.mkdir(parents=True)
    omp_dir = agents / "rex" / "omp-sessions" / "w"
    omp_dir.mkdir(parents=True)
    boss_base = tmp_path / "host-claude"
    (boss_base / "other").mkdir(parents=True)

    # duplicate answer: lower output first, higher second
    (claude_dir / "a_low.jsonl").write_text(
        cline("u-dupa", "m-dup", out=5, ts="2026-12-22T10:00:00Z", rid="req_dup") + "\n")
    (claude_dir / "b_high.jsonl").write_text(
        cline("u-dupb", "m-dup", out=80, ts="2026-12-22T10:00:01Z", rid="req_dup") + "\n")
    # same, reverse file order and outputs
    (claude_dir / "c_high.jsonl").write_text(
        cline("u-revb", "m-rev", out=90, ts="2026-12-22T11:00:00Z", rid="req_rev") + "\n")
    (claude_dir / "d_low.jsonl").write_text(
        cline("u-reva", "m-rev", out=7, ts="2026-12-22T11:00:01Z", rid="req_rev") + "\n")
    # removed answer
    removed_line = cline("u-removed", "m-removed", out=40, ts="2026-12-22T12:00:00Z", rid="req_rem")
    (claude_dir / "e_removed.jsonl").write_text(removed_line + "\n")
    # one-hour cache answer and both kinds
    one_line = cline("u-one", "m-one", out=20, ts="2026-12-22T13:00:00Z", cw=5_000,
                     one_hour=4_000, rid="req_one")
    both_line = cline("u-both", "m-both", out=20, ts="2026-12-22T13:30:00Z", cw=5_000,
                      one_hour=4_000, rid="req_both")
    (claude_dir / "f_hour.jsonl").write_text(one_line + "\n" + both_line + "\n")
    # unpriced model
    unpriced_line = cline("u-unpriced", "m-unpriced", out=11, ts="2026-12-22T14:00:00Z",
                          model="unpriced-model", rid="req_unpriced")
    (claude_dir / "g_unpriced.jsonl").write_text(unpriced_line + "\n")
    # price change mid-week: Wednesday before, Friday after
    before_line = cline("u-price-before", "m-price-before", out=12, ts="2026-12-23T10:00:00Z",
                        rid="req_pb")
    after_line = cline("u-price-after", "m-price-after", out=12, ts="2026-12-25T10:00:00Z",
                       rid="req_pa")
    (claude_dir / "h_price.jsonl").write_text(before_line + "\n" + after_line + "\n")
    # UTC Monday 00:30 = Sunday evening in New York: belongs to the prior week there
    sunday_line = cline("u-sunday", "m-sunday", out=30, ts="2026-12-28T00:30:00Z", rid="req_sun")
    (claude_dir / "i_sunday.jsonl").write_text(sunday_line + "\n")
    # existing pre-0254 row: known 1h tokens missing, cost too low
    old_line = cline("u-old", "m-old", out=25, ts="2026-12-22T15:00:00Z", cw=5_000,
                     one_hour=4_000, rid="req_old")
    old_message_id = message_key("m-old", "req_old")
    old_cost = row_cost(prices, OPUS, datetime(2026, 12, 22, 15, 0, tzinfo=UTC),
                        10, 25, 100, 5_000, None)
    old_row = ModelUsageEvent(
        id=uuid.uuid4(), agent_id=agent.id, task_id=task.id, harness="cli-bridge",
        head_run_id="head-old", locality="local", model=OPUS, provider="anthropic",
        session_id="s-old", message_uuid="u-old", message_id=old_message_id,
        input_tokens=10, output_tokens=25, cache_read_tokens=100, cache_write_tokens=5_000,
        cache_write_1h_tokens=None, **old_cost, ts=datetime(2026, 12, 22, 15, 0, tzinfo=UTC),
        source_file=str(claude_dir / "old.jsonl"), origin="chat",
        box_host_id=uuid.uuid4(),
    )
    # already right row
    right_line = cline("u-right", "m-right", out=20, ts="2026-12-22T16:00:00Z", cw=10,
                       one_hour=0, rid="req_right")
    right_id = message_key("m-right", "req_right")
    right_cost = row_cost(prices, OPUS, datetime(2026, 12, 22, 16, 0, tzinfo=UTC),
                          10, 20, 100, 10, 0)
    right_row = ModelUsageEvent(
        id=uuid.uuid4(), harness="cli-bridge", model=OPUS, provider="anthropic",
        session_id="s-right", message_uuid="u-right", message_id=right_id,
        input_tokens=10, output_tokens=20, cache_read_tokens=100, cache_write_tokens=10,
        cache_write_1h_tokens=0, **right_cost, ts=datetime(2026, 12, 22, 16, 0, tzinfo=UTC),
        source_file=str(claude_dir / "right.jsonl"), origin="chat",
    )
    (claude_dir / "j_old.jsonl").write_text(old_line + "\n")
    (claude_dir / "k_right.jsonl").write_text(right_line + "\n")
    # row before --since, deliberately wrong
    before_since = ModelUsageEvent(
        id=uuid.uuid4(), harness="cli-bridge", model=OPUS, provider="anthropic",
        session_id="s-before", message_uuid="u-before", input_tokens=1, output_tokens=1,
        cache_read_tokens=1, cache_write_tokens=1, cost_usd=123.0,
        ts=datetime(2026, 10, 1, tzinfo=UTC), source_file="before",
    )
    # omp: existing row lost its cache read; another missing
    omp_existing_line = _make_omp_line(
        short_id="a1", response_id="r1", input_tokens=717, output_tokens=159,
        cache_read=304256, cache_write=0, timestamp="2026-12-22T17:00:00.000Z",
    )
    omp_missing_line = _make_omp_line(
        short_id="a2", response_id="r2", input_tokens=10, output_tokens=5,
        cache_read=100, cache_write=0, timestamp="2026-12-22T17:00:01.000Z",
    )
    omp_file = omp_dir / "sess.jsonl"
    omp_file.write_text(omp_existing_line + "\n" + omp_missing_line + "\n")
    omp_sid = "2026-12-22T17-00-00-000Z_deadbeef"
    omp_row = ModelUsageEvent(
        id=uuid.uuid4(), harness="cli-bridge", model=OMP_MODEL, provider="mc-openai",
        session_id="sess", message_uuid="sess:r1", input_tokens=717, output_tokens=159,
        cache_read_tokens=0, cache_write_tokens=0,
        cost_usd=(717 * 0.6 + 159 * 2.2) / 1e6,
        ts=datetime(2026, 12, 22, 17, 0, tzinfo=UTC), source_file=str(omp_file),
        origin="chat",
    )
    # missing omp session uuid shape
    omp_sid = Path(omp_file).stem
    omp_row.message_uuid = f"{omp_sid}:r1"
    # outside operator terminal (not lead project folder)
    op_file = boss_base / "other" / "op.jsonl"
    op_line = cline("u-op", "m-op", out=13, ts="2026-12-22T18:00:00Z", rid="req_op")
    op_file.write_text(op_line + "\n")
    # broken file still yields its one valid line; unreadable symlink counted
    broken_file = claude_dir / "l_broken.jsonl"
    broken_line = cline("u-broken", "m-broken", out=44, ts="2026-12-22T19:00:00Z", rid="req_broken")
    broken_file.write_text("{not json\n" + broken_line + "\n")
    missing_link = omp_dir / "gone.jsonl"
    missing_link.symlink_to(tmp_path / "does-not-exist")

    removed_row = ModelUsageRemoved(
        id=uuid.uuid4(), harness="cli-bridge", model=OPUS, session_id="s1",
        message_uuid="u-removed", message_id=message_key("m-removed", "req_rem"),
        input_tokens=10, output_tokens=40, cache_read_tokens=100, cache_write_tokens=5_000,
        ts=datetime(2026, 12, 22, 12, 0, tzinfo=UTC),
        source_file=str(claude_dir / "e_removed.jsonl"), removed_at=datetime.now(UTC),
        reason="transcript", kept_id=uuid.uuid4(),
    )
    session.add_all([old_row, right_row, before_since, omp_row, removed_row])
    await session.commit()
    old_meta = (
        old_row.agent_id, old_row.task_id, old_row.harness, old_row.head_run_id,
        old_row.locality, old_row.session_id, old_row.origin, old_row.box_host_id,
        old_row.source_file,
    )
    right_snap = (right_row.id, right_row.output_tokens, right_row.cache_write_1h_tokens,
                  right_row.cost_usd, right_row.cost_fresh_usd)

    kwargs = {
        "since": datetime(2026, 10, 12, tzinfo=UTC), "tz": "America/New_York",
        "agent_base_paths": [str(agents)], "boss_base_paths": [str(boss_base)],
        "heads_root": str(tmp_path / "no-heads"), "places_root": str(tmp_path / "no-places"),
        "machine": True,
    }
    dry = await usage_backfill.run_backfill(session, apply=False, **kwargs)
    session.expire_all()
    after_dry = list((await session.exec(select(ModelUsageEvent))).all())
    assert len(after_dry) == 4  # dry run wrote nothing

    backup = make_backup(tmp_path)
    applied = await usage_backfill.run_backfill(
        session, apply=True, backup=backup, **kwargs,
    )
    assert applied.applied["inserted"] > 0 and applied.applied["updated"] >= 2
    assert applied.before.stats["broken_files"] == 1
    assert applied.before.stats["unreadable_files"] >= 1
    assert applied.before.stats["removed_skipped"] >= 1
    assert "unknown" not in json.dumps(applied.before.stats)

    # Dry-run "right afterwards" == applied "booked today" per week/program/model to the cent.
    assert {k: round(b.right_usd, 2) for k, b in dry.before.rows.items()} == {
        k: round(b.usd_booked, 2) for k, b in applied.after.rows.items()
    }
    assert {k: round(b.right_usd, 2) for k, b in dry.before.models.items()} == {
        k: round(b.usd_booked, 2) for k, b in applied.after.models.items()
    }

    session.expire_all()
    prices = list((await session.exec(select(ModelPrice))).all())
    rows = {r.message_uuid: r for r in (await session.exec(select(ModelUsageEvent))).all()}
    assert rows["u-dupa"].output_tokens == 80
    assert "u-dupb" not in rows
    assert rows["u-revb"].output_tokens == 90
    assert "u-removed" not in rows
    assert "u-one" in rows and rows["u-one"].cache_write_1h_tokens == 4_000
    assert "u-both" in rows and rows["u-both"].cache_write_1h_tokens == 4_000
    assert rows["u-unpriced"].cost_usd is None
    assert rows["u-price-before"].cost_usd == pytest.approx(
        cost_columns(match_price(OPUS, datetime(2026, 12, 23, 10, tzinfo=UTC), prices, 5110),
                     10, 12, 100, 5000, 0)["cost_usd"])
    assert rows["u-price-after"].cost_usd == pytest.approx(
        cost_columns(match_price(OPUS, datetime(2026, 12, 25, 10, tzinfo=UTC), prices, 5110),
                     10, 12, 100, 5000, 0)["cost_usd"])
    # Completed old row keeps every metadata field and gets 1h + new price.
    got_old = rows["u-old"]
    assert (got_old.agent_id, got_old.task_id, got_old.harness, got_old.head_run_id,
            got_old.locality, got_old.session_id, got_old.origin, got_old.box_host_id,
            got_old.source_file) == old_meta
    assert got_old.cache_write_1h_tokens == 4_000
    assert got_old.cost_usd == pytest.approx(
        row_cost(prices, OPUS, datetime(2026, 12, 22, 15, 0, tzinfo=UTC),
                 10, 25, 100, 5_000, 4_000)["cost_usd"])
    assert all(getattr(got_old, c) is not None for c in COST_COLUMNS)
    # Right row untouched.
    got_right = rows["u-right"]
    assert (got_right.id, got_right.output_tokens, got_right.cache_write_1h_tokens,
            got_right.cost_usd, got_right.cost_fresh_usd) == right_snap
    # Before --since untouched.
    assert rows["u-before"].cost_usd == 123.0 and rows["u-before"].output_tokens == 1
    # omp existing repaired and missing booked.
    got_omp = rows[f"{omp_sid}:r1"]
    assert (got_omp.input_tokens, got_omp.cache_read_tokens) == (717, 304256)
    assert got_omp.cost_usd == pytest.approx((717 * 0.6 + 304256 * 0.06 + 159 * 2.2) / 1e6)
    assert f"{omp_sid}:r2" in rows
    # Outside operator row: origin terminal, hashed source, separate table line.
    got_op = rows["u-op"]
    assert got_op.origin == "terminal"
    assert got_op.source_file != str(op_file)
    assert got_op.agent_id is None
    assert dry.before.stats.get("missing_no_agent", 0) == 0
    # New York Sunday night is in week 2026-12-21, not UTC week 2026-12-28.
    assert any(k[0] == "2026-12-21" for k in applied.after.rows)
    assert not any(k[0] == "2026-12-28" for k in applied.after.rows)
    # Broken file valid answer still booked.
    assert "u-broken" in rows
    # Metadata/attribution: task/cwd-attributed missing answer has agent and task.
    assert rows["u-dupa"].agent_id == agent.id
    assert rows["u-dupa"].task_id == task.id

    # Output: no paths; outside/inside and unknown-model line; second apply changes 0.
    text = usage_backfill.format_report(applied, "America/New_York")
    assert str(tmp_path) not in text
    assert "outside" in text and "inside" in text
    assert "unpriced-model" in text
    second = await usage_backfill.run_backfill(
        session, apply=True, backup=backup, **kwargs,
    )
    assert second.applied == {"updated": 0, "inserted": 0, "skipped": 0}
    assert second.after is not None
    assert all(b.missing_rows == 0 and b.too_low_rows == 0 for b in second.after.rows.values())
    for b in second.after.rows.values():
        assert round(b.usd_booked, 2) == round(b.right_usd, 2)


@pytest.mark.asyncio
async def test_worker_changing_or_inserting_between_plan_and_apply_is_not_overwritten_or_doubled(
    session, tmp_path, make_agent, make_board, make_task,
):
    agent = await make_agent(name="Rex")
    board = await make_board()
    task = await make_task(board.id, workspace_path=CWD)
    p = price("claude-sonnet-4-*", 3.0, 15.0, 0.3, 3.75, 10.0)
    session.add(p)
    agents = tmp_path / "agents"
    claude_dir = agents / "rex" / "claude-config" / "projects" / "proj"
    claude_dir.mkdir(parents=True)
    ts = "2026-12-22T10:00:00Z"
    f = claude_dir / "a.jsonl"
    f.write_text(
        cline("u1", "m1", out=80, ts=ts, rid="req_1") + "\n"
        + cline("u2", "m2", out=50, ts="2026-12-22T10:01:00Z", rid="req_2") + "\n"
    )
    mid1, mid2 = message_key("m1", "req_1"), message_key("m2", "req_2")
    row1 = ModelUsageEvent(
        id=uuid.uuid4(), agent_id=agent.id, task_id=task.id, harness="cli-bridge",
        model=OPUS, provider="anthropic", session_id="s1", message_uuid="u1",
        message_id=mid1, input_tokens=10, output_tokens=5, cache_read_tokens=100,
        cache_write_tokens=5_000, cache_write_1h_tokens=0,
        **row_cost([p], OPUS, datetime(2026, 12, 22, 10, tzinfo=UTC), 10, 5, 100, 5000, 0),
        ts=datetime(2026, 12, 22, 10, tzinfo=UTC), source_file=str(f), origin="chat",
    )
    session.add(row1)
    await session.commit()
    row1_id = row1.id
    worker_cost = row_cost([p], OPUS, datetime(2026, 12, 22, 10, 1, tzinfo=UTC), 10, 60, 100, 5000, 0)

    real_aggregate = usage_backfill._aggregate
    calls = 0

    async def with_worker(*args, **kwargs):
        nonlocal calls
        result = await real_aggregate(*args, **kwargs)
        calls += 1
        if calls == 1:
            # The worker raises row1 above our line and books m2 above ours
            # between planning and apply.
            cur = await session.get(ModelUsageEvent, row1_id)
            cur.output_tokens = 120
            cur.cost_usd = 99.0
            session.add(ModelUsageEvent(
                id=uuid.uuid4(), agent_id=agent.id, task_id=task.id, harness="cli-bridge",
                model=OPUS, provider="anthropic", session_id="s1", message_uuid="u2-worker",
                message_id=mid2, input_tokens=10, output_tokens=60, cache_read_tokens=100,
                cache_write_tokens=5_000, cache_write_1h_tokens=0,
                **worker_cost,
                ts=datetime(2026, 12, 22, 10, 1, tzinfo=UTC), source_file=str(f), origin="chat",
            ))
            await session.commit()
        return result

    original = usage_backfill._aggregate
    usage_backfill._aggregate = with_worker
    try:
        backup = make_backup(tmp_path)
        run = await usage_backfill.run_backfill(
            session, apply=True, backup=backup, since=datetime(2026, 10, 12, tzinfo=UTC),
            agent_base_paths=[str(agents)], boss_base_paths=[],
            heads_root=str(tmp_path / "h"), places_root=str(tmp_path / "p"),
            agent_slug_map={"rex": agent.id},
            task_workspace_map={},
        )
    finally:
        usage_backfill._aggregate = original
    session.expire_all()
    rows = list((await session.exec(select(ModelUsageEvent))).all())
    assert len(rows) == 2
    by_mid = {r.message_id: r for r in rows}
    assert by_mid[mid1].output_tokens == 120 and by_mid[mid1].cost_usd == 99.0
    assert by_mid[mid2].output_tokens == 60
    assert by_mid[mid2].message_uuid == "u2-worker"
    assert run.applied["inserted"] == 0


@pytest.mark.asyncio
async def test_backup_validation_lock_unknown_model_and_uncertain_note(session, tmp_path):
    p = price("claude-sonnet-4-*", 3.0, 15.0, 0.3, 3.75, 10.0)
    session.add(p)
    session.add(ModelUsageEvent(
        id=uuid.uuid4(), harness="cli-bridge", model="", provider=None, session_id="s",
        message_uuid="unknown-model", input_tokens=10, output_tokens=1, cache_read_tokens=0,
        cache_write_tokens=0, cost_usd=0.05, ts=datetime(2026, 12, 22, tzinfo=UTC),
        source_file="f",
    ))
    session.add(ModelUsageEvent(
        id=uuid.uuid4(), harness="cli-bridge", model=OPUS, provider="anthropic", session_id="s",
        message_uuid="uncertain-one", input_tokens=10, output_tokens=1, cache_read_tokens=0,
        cache_write_tokens=1_000, cache_write_1h_tokens=None,
        cost_usd=(10 * 3 + 1 * 15 + 1_000 * 3.75) / 1e6,
        ts=datetime(2026, 12, 22, 1, tzinfo=UTC), source_file="f",
    ))
    await session.commit()

    with pytest.raises(usage_backfill.BackupError):
        await usage_backfill.run_backfill(
            session, apply=True, agent_base_paths=[], boss_base_paths=[],
            heads_root=str(tmp_path / "h"), places_root=str(tmp_path / "p"),
        )
    good = make_backup(tmp_path)
    usage_backfill.check_backup(good)
    with pytest.raises(usage_backfill.BackupError):
        usage_backfill.check_backup(make_backup(tmp_path, age=7_200))
    bad = tmp_path / "bad.sql.gz"
    bad.write_bytes(b"not gzip")
    with pytest.raises(usage_backfill.BackupError):
        usage_backfill.check_backup(bad)
    with pytest.raises(usage_backfill.BackupError):
        usage_backfill.check_backup(tmp_path / "missing.gz")

    async with usage_backfill._local_lock:
        with pytest.raises(usage_backfill.BackfillBusy):
            await usage_backfill.run_backfill(
                session, agent_base_paths=[], boss_base_paths=[],
                heads_root=str(tmp_path / "h"), places_root=str(tmp_path / "p"),
            )

    run = await usage_backfill.run_backfill(
        session, agent_base_paths=[], boss_base_paths=[],
        heads_root=str(tmp_path / "h"), places_root=str(tmp_path / "p"),
    )
    text = usage_backfill.format_report(run, "UTC")
    assert "(unknown model)" in text
    assert "1h share unknown" in text
    assert "?" in text


@pytest.mark.asyncio
async def test_better_line_keeps_uuids_and_keeps_row_when_another_uuid_was_removed(
    session, tmp_path, make_agent, make_board, make_task,
):
    agent = await make_agent(name="Rex")
    board = await make_board()
    task = await make_task(board.id, workspace_path=CWD)
    p = price("claude-sonnet-4-*", 3.0, 15.0, 0.3, 3.75, 10.0)
    session.add(p)
    agents = tmp_path / "agents"
    d = agents / "rex" / "claude-config" / "projects" / "proj"
    d.mkdir(parents=True)
    key1 = message_key("m1", "r1")
    key2 = message_key("m2", "r2")
    # First file carries the low line under u-first; second file the better line.
    f1 = d / "a.jsonl"
    f2 = d / "b.jsonl"
    f1.write_text(cline("u-first", "m1", out=5, ts="2026-12-22T10:00:00Z", rid="r1") + "\n")
    f2.write_text(
        cline("u-better", "m1", out=80, ts="2026-12-22T10:00:01Z", rid="r1") + "\n"
        + cline("u-keep", "m2", out=5, ts="2026-12-22T10:00:02Z", rid="r2") + "\n"
        + cline("u-removed-line", "m2", out=90, ts="2026-12-22T10:00:03Z", rid="r2") + "\n"
    )
    old1 = ModelUsageEvent(
        id=uuid.uuid4(), agent_id=agent.id, task_id=task.id, harness="cli-bridge",
        model=OPUS, provider="anthropic", session_id="s1", message_uuid="u-first",
        message_id=None, input_tokens=10, output_tokens=5, cache_read_tokens=100,
        cache_write_tokens=5_000, cache_write_1h_tokens=0,
        **row_cost([p], OPUS, datetime(2026, 12, 22, 10, tzinfo=UTC), 10, 5, 100, 5000, 0),
        ts=datetime(2026, 12, 22, 10, tzinfo=UTC), source_file=str(f1), origin="chat",
    )
    old2 = ModelUsageEvent(
        id=uuid.uuid4(), agent_id=agent.id, task_id=task.id, harness="cli-bridge",
        model=OPUS, provider="anthropic", session_id="s2", message_uuid="u-keep",
        message_id=None, input_tokens=10, output_tokens=5, cache_read_tokens=100,
        cache_write_tokens=5_000, cache_write_1h_tokens=0,
        **row_cost([p], OPUS, datetime(2026, 12, 22, 10, 0, 2, tzinfo=UTC), 10, 5, 100, 5000, 0),
        ts=datetime(2026, 12, 22, 10, 0, 2, tzinfo=UTC), source_file=str(f2), origin="chat",
    )
    removed = ModelUsageRemoved(
        id=uuid.uuid4(), harness="cli-bridge", model=OPUS, session_id="s2",
        message_uuid="u-removed-line", message_id=key2,
        input_tokens=10, output_tokens=90, cache_read_tokens=100, cache_write_tokens=5000,
        ts=datetime(2026, 12, 22, 10, 0, 3, tzinfo=UTC), source_file=str(f2),
        removed_at=datetime.now(UTC), reason="transcript", kept_id=old2.id,
    )
    session.add_all([old1, old2, removed])
    await session.commit()
    run = await usage_backfill.run_backfill(
        session, apply=True, backup=make_backup(tmp_path),
        since=datetime(2026, 10, 12, tzinfo=UTC),
        agent_base_paths=[str(agents)], boss_base_paths=[], heads_root=str(tmp_path / "h"),
        places_root=str(tmp_path / "p"), agent_slug_map={"rex": agent.id},
        task_workspace_map={}, machine=True,
    )
    session.expire_all()
    rows = {r.message_uuid: r for r in (await session.exec(select(ModelUsageEvent))).all()}
    assert set(rows) == {"u-first", "u-keep"}
    assert rows["u-first"].output_tokens == 80
    assert rows["u-first"].message_id == key1
    assert rows["u-keep"].output_tokens == 90
    assert rows["u-keep"].message_id == key2
    assert run.applied == {"updated": 2, "inserted": 0, "skipped": 0}


@pytest.mark.asyncio
async def test_machine_off_does_not_open_host_folders_and_says_so(
    session, tmp_path, monkeypatch,
):
    host = tmp_path / "host-projects"
    (host / "other").mkdir(parents=True)
    (host / "other" / "op.jsonl").write_text(
        cline("u-host", "m-host", out=10, ts="2026-12-22T10:00:00Z", rid="req_host") + "\n")
    real_glob = Path.glob

    def guarded(self, pattern, *args, **kwargs):
        if "host-projects" in str(self):
            raise AssertionError("host folder opened while machine is off")
        return real_glob(self, pattern, *args, **kwargs)

    monkeypatch.setattr(Path, "glob", guarded)
    run = await usage_backfill.run_backfill(
        session, agent_base_paths=[], boss_base_paths=[str(host)],
        heads_root=str(tmp_path / "h"), places_root=str(tmp_path / "p"), machine=False,
    )
    text = usage_backfill.format_report(run, "UTC")
    assert "left out" in text
    assert run.stats["machine_off"] == 1
    assert (await session.exec(select(ModelUsageEvent))).all() == []


@pytest.mark.asyncio
async def test_no_price_now_keeps_booked_cost_and_prints_count(
    session, tmp_path,
):
    p = price("claude-sonnet-4-*", 3.0, 15.0, 0.3, 3.75, 10.0)
    session.add(p)
    f = tmp_path / "a.jsonl"
    f.write_text(cline("u1", "m1", out=40, ts="2026-12-22T10:00:00Z", rid="req") + "\n")
    row = ModelUsageEvent(
        id=uuid.uuid4(), harness="cli-bridge", model="gone-model", provider="anthropic",
        session_id="s", message_uuid="u1", message_id=message_key("m1", "req"),
        input_tokens=1, output_tokens=1, cache_read_tokens=0, cache_write_tokens=0,
        cost_usd=12.34, cost_fresh_usd=1.0, cost_cache_read_usd=0.0,
        cost_cache_write_5m_usd=0.0, cost_cache_write_1h_usd=0.0,
        ts=datetime(2026, 12, 22, 9, tzinfo=UTC), source_file=str(f), origin="chat",
    )
    session.add(row)
    await session.commit()
    # Place the transcript under an agent base so the backfill reads it.
    agent_dir = tmp_path / "agents" / "rex" / "claude-config" / "projects" / "proj"
    agent_dir.mkdir(parents=True)
    row.source_file = str(agent_dir / "a.jsonl")
    (agent_dir / "a.jsonl").write_text(f.read_text())
    row.ts = datetime(2026, 12, 22, 10, tzinfo=UTC)
    row.message_id = message_key("m1", "req")
    await session.commit()
    run = await usage_backfill.run_backfill(
        session, apply=True, backup=make_backup(tmp_path),
        agent_base_paths=[str(tmp_path / "agents")], boss_base_paths=[],
        heads_root=str(tmp_path / "h"), places_root=str(tmp_path / "p"),
        agent_slug_map={}, task_workspace_map={}, machine=True,
    )
    session.expire_all()
    got = (await session.exec(select(ModelUsageEvent))).one()
    assert got.cost_usd == pytest.approx(12.34)
    assert got.cost_fresh_usd is None and got.cost_cache_read_usd is None
    assert got.input_tokens == 10 and got.output_tokens == 40
    text = usage_backfill.format_report(run, "UTC")
    assert "kept old cost" in text and "1" in text


def test_backup_data_block_count_and_old_copy(tmp_path):
    # check_backup requires the model_usage_events data block and enough rows.
    with pytest.raises(usage_backfill.BackupError):
        usage_backfill.check_backup(make_backup(tmp_path, content=dump_sql(usage_rows=None)), min_rows=1)
    with pytest.raises(usage_backfill.BackupError):
        usage_backfill.check_backup(make_backup(tmp_path, content=dump_sql(usage_rows=1)), min_rows=2)
    usage_backfill.check_backup(make_backup(tmp_path, content=dump_sql(usage_rows=2)), min_rows=2)
    # Raw custom format without pg_restore says which command makes the right file.
    custom = tmp_path / "custom.dump"
    custom.write_bytes(b"PGDMP\x00not-a-plain-gzip")
    try:
        usage_backfill.check_backup(custom, min_rows=0)
    except usage_backfill.BackupError as exc:
        assert "pg_dump" in str(exc) or "pg_restore" in str(exc)


@pytest.mark.asyncio
async def test_collector_and_script_agree_field_by_field_and_are_idempotent_both_ways(
    session, tmp_path, make_agent, make_board, make_task,
):
    await make_agent(name="Rex")
    board = await make_board()
    task = await make_task(board.id, workspace_path=CWD)
    base_opus = price("claude-sonnet-4-*", 3.0, 15.0, 0.3, 3.75, 10.0)
    step_opus = ModelPrice(
        id=uuid.uuid4(), model_pattern="claude-sonnet-4-*", input_per_mtok=10.0,
        output_per_mtok=50.0, cache_read_per_mtok=1.0, cache_write_per_mtok=5.0,
        cache_write_1h_per_mtok=20.0, prompt_over_tokens=1_000, priority=80,
        valid_from=datetime(2020, 1, 1, tzinfo=UTC), currency="USD",
    )
    omp_p = price(OMP_MODEL, 0.6, 2.2, 0.06, 0.12)
    session.add_all([base_opus, step_opus, omp_p])

    agents = tmp_path / "agents"
    claude_dir = agents / "rex" / "claude-config" / "projects" / "proj"
    omp_dir = agents / "rex" / "omp-sessions" / "w"
    claude_dir.mkdir(parents=True)
    omp_dir.mkdir(parents=True)
    boss = tmp_path / "boss-projects"
    (boss / "other").mkdir(parents=True)
    places = tmp_path / "places"
    place_id = uuid.uuid4()
    place_dir = places / str(place_id) / "omp" / "w"
    place_dir.mkdir(parents=True)
    heads = tmp_path / "heads"
    run_id = str(uuid.uuid4())
    head_dir = heads / run_id
    (head_dir / "claude-config" / "projects" / "proj").mkdir(parents=True)
    (head_dir / "spec.json").write_text(json.dumps({
        "run_id": run_id, "harness": "claude", "task_id": str(task.id), "locality": "local",
    }))

    def with_session(text_line: str, session_id: str) -> str:
        d = json.loads(text_line)
        d["sessionId"] = session_id
        return json.dumps(d)

    f_dup1 = claude_dir / "a1_dup_low.jsonl"
    f_dup2 = claude_dir / "a2_dup_high.jsonl"
    f_dup1.write_text(with_session(cline("dup_first", "m_dup", out=5, ts="2026-12-22T10:00:00Z",
                                         cw=10, rid="r_dup"), "s-first") + "\n")
    f_dup2.write_text(with_session(cline("dup_second", "m_dup", out=90, ts="2026-12-22T10:00:01Z",
                                         cw=10, rid="r_dup"), "s-second") + "\n")
    (claude_dir / "c_multi.jsonl").write_text(
        cline("multi1", "m_multi", out=5, ts="2026-12-22T10:00:02Z", cw=10, rid="r_multi") + "\n"
        + cline("multi2", "m_multi", out=80, ts="2026-12-22T10:00:03Z", cw=10, rid="r_multi") + "\n"
    )
    f_old = claude_dir / "d_old.jsonl"
    f_old.write_text(cline("u_old", "m_old", out=40, ts="2026-12-22T10:00:04Z", cw=10, rid="r_old") + "\n")
    (claude_dir / "e_removed.jsonl").write_text(
        cline("u_removed", "m_removed", out=30, ts="2026-12-22T10:00:05Z", cw=10, rid="r_removed") + "\n"
    )
    (claude_dir / "f_prompt.jsonl").write_text(
        cline("u_prompt", "m_prompt", out=20, ts="2026-12-22T10:00:06Z", inp=50_000, cw=10,
              rid="r_prompt") + "\n"
    )
    omp_file = omp_dir / "sess.jsonl"
    omp_file.write_text(
        _make_omp_line(short_id="o1", response_id="rdup", input_tokens=50_000, output_tokens=10,
                       cache_read=0, cache_write=0, timestamp="2026-12-22T10:00:07Z") + "\n"
        + _make_omp_line(short_id="o2", response_id="rdup", input_tokens=50_000, output_tokens=10,
                         cache_read=0, cache_write=0, timestamp="2026-12-22T10:00:08Z") + "\n"
    )
    place_file = place_dir / "place.jsonl"
    place_file.write_text(
        _make_omp_line(short_id="p1", response_id="rp", input_tokens=100, output_tokens=7,
                       cache_read=50, cache_write=0, timestamp="2026-12-22T10:00:09Z") + "\n"
    )
    (head_dir / "claude-config" / "projects" / "proj" / "head.jsonl").write_text(
        cline("u_head", "m_head", out=15, ts="2026-12-22T10:00:10Z", cw=10, rid="r_head") + "\n"
    )
    outside_file = boss / "other" / "op.jsonl"
    outside_file.write_text(with_session(
        cline("u_op", "m_op", out=11, ts="2026-12-22T10:00:11Z", cw=10, rid="r_op"),
        "outside-session",
    ) + "\n")

    old_cost = row_cost([base_opus], OPUS, datetime(2026, 12, 22, 10, tzinfo=UTC), 1, 10, 1, 0, 0)
    expected_prompt_cost = cost_columns(
        match_price(OPUS, datetime(2026, 12, 22, 10, 0, 6, tzinfo=UTC),
                    [base_opus, step_opus], 50_000 + 100 + 10),
        50_000, 20, 100, 10, 0,
    )["cost_usd"]

    async def seed_legacy():
        session.add(ModelUsageEvent(
            id=uuid.uuid4(), harness="cli-bridge", model=OPUS, provider="anthropic",
            session_id="s1", message_uuid="u_old", message_id=None,
            input_tokens=1, output_tokens=10, cache_read_tokens=1, cache_write_tokens=0,
            cost_usd=old_cost["cost_usd"], ts=datetime(2026, 12, 22, 10, tzinfo=UTC),
            source_file=str(f_old), origin="chat",
        ))
        session.add(ModelUsageRemoved(
            id=uuid.uuid4(), harness="cli-bridge", model=OPUS, session_id="s1",
            message_uuid="u_removed", message_id=None, input_tokens=10, output_tokens=30,
            cache_read_tokens=100, cache_write_tokens=0,
            ts=datetime(2026, 12, 22, 10, tzinfo=UTC), source_file=str(claude_dir / "e_removed.jsonl"),
            removed_at=datetime.now(UTC), reason="transcript", kept_id=uuid.uuid4(),
        ))
        await session.commit()

    async def clear_usage():
        await session.execute(delete(ModelUsageEvent))
        await session.execute(delete(ModelUsageHarvestState))
        await session.execute(delete(ModelUsageRemoved))
        await session.commit()

    async def all_rows():
        session.expire_all()
        return list((await session.exec(select(ModelUsageEvent))).all())

    def norm(value):
        if isinstance(value, datetime):
            v = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
            return v.isoformat()
        if isinstance(value, float):
            return round(value, 10)
        if isinstance(value, uuid.UUID):
            return str(value)
        return value

    fields = (
        "agent_id", "task_id", "harness", "head_run_id", "locality", "model", "provider",
        "session_id", "message_uuid", "message_id", "input_tokens", "output_tokens",
        "cache_read_tokens", "cache_write_tokens", "cache_write_1h_tokens", *COST_COLUMNS,
        "ts", "source_file", "origin", "box_host_id",
    )

    def snapshot(rows):
        return [
            {name: norm(getattr(row, name)) for name in fields}
            for row in sorted(rows, key=lambda r: (str(r.message_uuid), str(r.message_id), str(r.source_file)))
        ]

    harvest_kwargs = {
        "machine": True,
        "agent_base_paths": [str(agents)],
        "boss_base_paths": [str(boss)],
        "grok_log_path": str(tmp_path / "none-grok.jsonl"),
        "grok_sessions_path": str(tmp_path / "none-grok-sessions"),
        "hermes_state_db_path": str(tmp_path / "none-hermes.db"),
        "heads_root": str(heads),
        "places_root": str(places),
    }
    script_kwargs = {
        "since": datetime(2026, 10, 12, tzinfo=UTC),
        "tz": "UTC",
        "machine": True,
        "agent_base_paths": [str(agents)],
        "boss_base_paths": [str(boss)],
        "heads_root": str(heads),
        "places_root": str(places),
    }

    # Collector first, script second: script changes nothing.
    await seed_legacy()
    await run_harvest(session, **harvest_kwargs)
    collector_rows = await all_rows()
    collector_snap = snapshot(collector_rows)
    by_uuid = {r.message_uuid: r for r in collector_rows}
    assert by_uuid["dup_first"].output_tokens == 90
    assert by_uuid["dup_first"].session_id == "s-first"
    assert by_uuid["dup_first"].source_file == str(f_dup1)
    assert by_uuid["u_head"].head_run_id == run_id
    assert by_uuid["u_op"].origin == "terminal"
    assert by_uuid["u_op"].session_id != "outside-session"
    assert by_uuid["u_old"].message_id == message_key("m_old", "r_old")
    assert "u_removed" not in by_uuid
    prompt_row = by_uuid["u_prompt"]
    assert prompt_row.cost_usd == pytest.approx(expected_prompt_cost)

    second = await usage_backfill.run_backfill(
        session, apply=True, backup=make_backup(tmp_path), **script_kwargs,
    )
    assert (second.applied["updated"], second.applied["inserted"]) == (0, 0)
    assert snapshot(await all_rows()) == collector_snap

    # Script first, collector second: collector changes nothing.
    await clear_usage()
    await seed_legacy()
    scripted = await usage_backfill.run_backfill(
        session, apply=True, backup=make_backup(tmp_path), **script_kwargs,
    )
    script_rows = await all_rows()
    script_snap = snapshot(script_rows)

    # Alone, each books the same rows. Only the name kept for the answer may
    # differ (the best line's or the first line's): message_id is the key.
    def unnamed(rows):
        return sorted(({k: v for k, v in r.items() if k != "message_uuid"} for r in rows), key=str)

    assert unnamed(script_snap) == unnamed(collector_snap)
    collector2 = await run_harvest(session, **harvest_kwargs)
    assert collector2.get("new_events", 0) == 0
    assert collector2.get("raised_events", 0) == 0
    assert snapshot(await all_rows()) == script_snap
    assert scripted.applied["inserted"] > 0


def test_omp_duplicate_uuid_is_not_its_own_predecessor(tmp_path):
    from app.services.token_harvester import harvest_file

    f = tmp_path / "sess.jsonl"
    l1 = _make_omp_line(short_id="a1", response_id="r1", input_tokens=50_000,
                        output_tokens=10, cache_read=0, cache_write=0,
                        timestamp="2026-12-22T10:00:00Z")
    l2 = _make_omp_line(short_id="a2", response_id="r1", input_tokens=50_000,
                        output_tokens=10, cache_read=0, cache_write=0,
                        timestamp="2026-12-22T10:00:01Z")
    f.write_text(l1 + "\n" + l2 + "\n")
    records = harvest_file(str(f))
    assert [(r["input_tokens"], r["cache_read_tokens"]) for r in records] == [
        (50_000, 0), (50_000, 0),
    ]


def test_new_script_cli_requires_backup_for_apply(monkeypatch, capsys):
    from scripts import backfill_usage_from_transcripts

    monkeypatch.setattr("sys.argv", ["backfill_usage_from_transcripts", "--apply"])
    with pytest.raises(SystemExit):
        backfill_usage_from_transcripts.main()
    assert "--backup" in capsys.readouterr().err


def test_old_omp_cli_requires_backup_when_applying(monkeypatch, capsys):
    from scripts import backfill_omp_token_deltas

    monkeypatch.setattr("sys.argv", ["backfill_omp_token_deltas"])
    with pytest.raises(SystemExit):
        backfill_omp_token_deltas.main()
    assert "--backup" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_old_dump_copied_anew_is_rejected_by_row_count(session, tmp_path):
    session.add(price("claude-sonnet-4-*", 3.0, 15.0, 0.3, 3.75, 10.0))
    for i in range(3):
        session.add(ModelUsageEvent(
            id=uuid.uuid4(), harness="cli-bridge", model=OPUS, provider="anthropic",
            session_id="s", message_uuid=f"old-{i}", input_tokens=1, output_tokens=1,
            ts=datetime(2026, 12, 22, tzinfo=UTC),
            harvested_at=datetime.now(UTC) - timedelta(hours=2), source_file="f",
        ))
    await session.commit()
    kwargs = {
        "apply": True, "agent_base_paths": [], "boss_base_paths": [],
        "heads_root": str(tmp_path / "h"), "places_root": str(tmp_path / "p"),
        "machine": False,
    }
    with pytest.raises(usage_backfill.BackupError):
        await usage_backfill.run_backfill(
            session, backup=make_backup(tmp_path, content=dump_sql(usage_rows=2)), **kwargs,
        )
    run = await usage_backfill.run_backfill(
        session, backup=make_backup(tmp_path, content=dump_sql(usage_rows=3)), **kwargs,
    )
    assert run.applied["updated"] == 0


@pytest.mark.asyncio
async def test_broken_off_apply_prints_state(session, tmp_path, monkeypatch, capsys):
    async def fail(*args, **kwargs):
        kwargs["done"]["updated"] = 1
        raise RuntimeError("boom")

    monkeypatch.setattr(usage_backfill, "_apply_batch", fail)
    with pytest.raises(RuntimeError):
        await usage_backfill.run_backfill(
            session, apply=True, backup=make_backup(tmp_path),
            agent_base_paths=[], boss_base_paths=[],
            heads_root=str(tmp_path / "h"), places_root=str(tmp_path / "p"),
            machine=False,
        )
    assert "backfill stopped: updated=1" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_the_report_after_writing_can_still_read_the_prices(session, tmp_path):
    """Seen on a real database: everything was written, then the report ended
    with an error. A row whose 1-hour share nobody knows needs a price again."""
    ts = datetime(2026, 12, 22, 10, tzinfo=UTC)
    p = price("claude-sonnet-4-*", 3.0, 15.0, 0.3, 3.75, 6.0)
    session.add(p)
    session.add(ModelUsageEvent(
        harness="cli-bridge", model=OPUS, provider="anthropic", session_id="s", message_uuid="u-gone",
        input_tokens=10, output_tokens=5, cache_read_tokens=100, cache_write_tokens=1_000,
        **row_cost([p], OPUS, ts, 10, 5, 100, 1_000, None), ts=ts, source_file="gone.jsonl", origin="chat",
    ))
    await session.commit()
    run = await usage_backfill.run_backfill(
        session, apply=True, backup=make_backup(tmp_path, content=dump_sql(usage_rows=1)), machine=False,
        agent_base_paths=[], boss_base_paths=[], heads_root=str(tmp_path / "h"), places_root=str(tmp_path / "p"),
    )
    assert "1h share unknown" in usage_backfill.format_report(run, "UTC")
