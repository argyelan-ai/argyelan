"""One API answer is booked once, however many transcript lines carry it.

Claude Code writes one answer (``message.id``) as several lines, each with its
own ``uuid`` and the same usage. Dedup on ``uuid`` alone booked every line
(measured: 1.8x tokens and cost). The harvester now books ONE row per answer
(``message_id`` column): the line with the highest output wins, on a tie the
last one, and the row follows later, larger lines — across harvest runs, files
and re-reads. Fixtures follow the real shapes; names, paths and contents are
synthetic.
"""
from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlmodel import SQLModel, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.model_usage import (
    ModelPrice,
    ModelUsageEvent,
    ModelUsageHarvestState,
    ModelUsageRemoved,
)
from app.services import token_harvester
from app.services.token_harvester import run_harvest

CWD = "/work/mission-control"


def line(uuid_, mid, *, out, inp=10, cr=100, cw=5, rid="req_1", ts="2026-06-01T10:00:00.000Z",
         model="claude-sonnet-4-6", with_id=True):
    msg = {"role": "assistant", "model": model,
           "usage": {"input_tokens": inp, "output_tokens": out,
                     "cache_read_input_tokens": cr, "cache_creation_input_tokens": cw}}
    if with_id:
        msg["id"] = mid
    d = {"type": "assistant", "uuid": uuid_, "sessionId": "s1", "timestamp": ts, "cwd": CWD,
         "gitBranch": "feat/x", "message": msg}
    if rid is not None:
        d["requestId"] = rid
    return json.dumps(d)


@pytest.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as s:
        s.add(ModelPrice(id=uuid.uuid4(), model_pattern="claude-sonnet-4-*", input_per_mtok=3.0,
                         output_per_mtok=15.0, cache_read_per_mtok=0.3, cache_write_per_mtok=3.75,
                         priority=80, valid_from=datetime(2020, 1, 1, tzinfo=timezone.utc)))
        await s.commit()
        yield s
    await engine.dispose()


def agent_dir(tmp_path):
    d = tmp_path / "agents" / "rex" / "claude-config" / "projects" / "proj"
    d.mkdir(parents=True, exist_ok=True)
    return d


async def harvest(db, tmp_path):
    return await run_harvest(db, agent_base_paths=[str(tmp_path / "agents")],
                             boss_base_paths=[], agent_slug_map={})


async def rows(db):
    return (await db.exec(select(ModelUsageEvent).order_by(ModelUsageEvent.message_uuid))).all()


async def reset_state(db):
    for st in (await db.exec(select(ModelUsageHarvestState))).all():
        await db.delete(st)
    await db.commit()


def cost(inp, out, cr, cw):
    return (inp * 3.0 + out * 15.0 + cr * 0.3 + cw * 3.75) / 1e6


@pytest.mark.asyncio
class TestOneRowPerAnswer:
    async def test_lines_of_one_answer_in_one_run_book_once(self, tmp_path, db):
        f = agent_dir(tmp_path) / "a.jsonl"
        f.write_text("\n".join([line("u1", "m1", out=5), line("u2", "m1", out=5),
                                line("u3", "m1", out=120)]) + "\n")
        await harvest(db, tmp_path)
        (row,) = await rows(db)
        assert row.output_tokens == 120 and row.message_id == "m1|req_1"
        assert row.cost_usd == pytest.approx(cost(10, 120, 100, 5))

    async def test_intermediate_then_final_across_two_runs_raises_the_row(self, tmp_path, db):
        f = agent_dir(tmp_path) / "a.jsonl"
        f.write_text(line("u1", "m1", out=5) + "\n")
        await harvest(db, tmp_path)
        with f.open("a") as fh:
            fh.write(line("u2", "m1", out=80, ts="2026-06-01T10:00:09.000Z") + "\n")
        await harvest(db, tmp_path)
        (row,) = await rows(db)
        assert row.output_tokens == 80
        assert row.ts.replace(tzinfo=timezone.utc) == datetime(2026, 6, 1, 10, 0, 9, tzinfo=timezone.utc)
        assert row.cost_usd == pytest.approx(cost(10, 80, 100, 5))

    async def test_final_then_a_smaller_late_line_changes_nothing(self, tmp_path, db):
        f = agent_dir(tmp_path) / "a.jsonl"
        f.write_text(line("u1", "m1", out=80) + "\n")
        await harvest(db, tmp_path)
        with f.open("a") as fh:
            fh.write(line("u2", "m1", out=5) + "\n")
        await harvest(db, tmp_path)
        (row,) = await rows(db)
        assert row.output_tokens == 80

    async def test_reading_everything_again_changes_nothing(self, tmp_path, db):
        f = agent_dir(tmp_path) / "a.jsonl"
        f.write_text("\n".join([line("u1", "m1", out=5), line("u2", "m1", out=80),
                                line("u3", "m2", out=7, rid="req_2")]) + "\n")
        await harvest(db, tmp_path)
        before = [(r.message_uuid, r.output_tokens, r.cost_usd) for r in await rows(db)]
        for _ in range(2):
            await reset_state(db)
            await harvest(db, tmp_path)
        assert [(r.message_uuid, r.output_tokens, r.cost_usd) for r in await rows(db)] == before
        assert len(before) == 2

    async def test_the_same_answer_in_two_files_counts_once(self, tmp_path, db):
        d = agent_dir(tmp_path)
        (d / "parent.jsonl").write_text(line("u1", "m1", out=80) + "\n")
        (d / "fork.jsonl").write_text(line("u9", "m1", out=80) + "\n")
        await harvest(db, tmp_path)
        assert len(await rows(db)) == 1

    async def test_the_larger_copy_wins_across_files(self, tmp_path, db):
        d = agent_dir(tmp_path)
        (d / "a_fork.jsonl").write_text(line("u9", "m1", out=5) + "\n")
        (d / "b_parent.jsonl").write_text(line("u1", "m1", out=80) + "\n")
        await harvest(db, tmp_path)
        (row,) = await rows(db)
        assert row.output_tokens == 80

    async def test_other_request_with_the_same_message_id_is_another_answer(self, tmp_path, db):
        f = agent_dir(tmp_path) / "a.jsonl"
        f.write_text(line("u1", "m1", out=5, rid="req_1") + "\n" + line("u2", "m1", out=6, rid="req_2") + "\n")
        await harvest(db, tmp_path)
        assert len(await rows(db)) == 2

    async def test_minimax_shape_no_request_id_input_changes(self, tmp_path, db):
        """A provider behind Claude Code: no requestId, the input differs per
        line and the closing line (the only one with output) has the smaller
        input. All four numbers come from that one line."""
        f = agent_dir(tmp_path) / "a.jsonl"
        f.write_text("\n".join([line("u1", "mm", out=0, inp=43607, rid=None),
                                line("u2", "mm", out=0, inp=43607, rid=None),
                                line("u3", "mm", out=216, inp=43378, rid=None)]) + "\n")
        await harvest(db, tmp_path)
        (row,) = await rows(db)
        assert (row.input_tokens, row.output_tokens, row.message_id) == (43378, 216, "mm")

    async def test_tie_takes_the_last_line(self, tmp_path, db):
        f = agent_dir(tmp_path) / "a.jsonl"
        f.write_text(line("u1", "m1", out=0, inp=50) + "\n" + line("u2", "m1", out=0, inp=70) + "\n")
        await harvest(db, tmp_path)
        (row,) = await rows(db)
        assert row.input_tokens == 70

    async def test_tie_across_two_runs_takes_the_later_line(self, tmp_path, db):
        f = agent_dir(tmp_path) / "a.jsonl"
        f.write_text(line("u1", "m1", out=0, inp=50) + "\n")
        await harvest(db, tmp_path)
        with f.open("a") as fh:
            fh.write(line("u2", "m1", out=0, inp=70, ts="2026-06-01T10:00:02.000Z") + "\n")
        await harvest(db, tmp_path)
        (row,) = await rows(db)
        assert row.input_tokens == 70

    async def test_the_same_answer_as_lead_and_as_operator_counts_once(self, tmp_path, db):
        """A copy in another project folder has another source; still one answer."""
        base = tmp_path / "projects"
        for folder, uuid_ in (("-work-lead", "u1"), ("-work-other", "u9")):
            (base / folder).mkdir(parents=True)
            (base / folder / "s.jsonl").write_text(line(uuid_, "m1", out=80) + "\n")
        await run_harvest(db, agent_base_paths=[], boss_base_paths=[str(base)], agent_slug_map={},
                          boss_checkout_path="/work/lead", machine=True)
        (row,) = await rows(db)
        assert row.harness == "host"

    async def test_a_parallel_run_that_booked_first_is_raised(self, tmp_path, db, monkeypatch):
        """Another run books the answer between our lookup and our insert: the
        unique key refuses ours, the larger line still wins."""
        f = agent_dir(tmp_path) / "a.jsonl"
        f.write_text(line("u1", "m1", out=5) + "\n")
        await harvest(db, tmp_path)
        f.write_text(line("u1", "m1", out=5) + "\n" + line("u2", "m1", out=80) + "\n")
        real, blind = token_harvester._booked_rows, [2]

        async def lookup(session, column, values):
            if blind[0]:
                blind[0] -= 1
                return []
            return await real(session, column, values)

        monkeypatch.setattr(token_harvester, "_booked_rows", lookup)
        await harvest(db, tmp_path)
        (row,) = await rows(db)
        assert row.output_tokens == 80

    async def test_a_line_written_right_after_the_read_is_not_skipped(self, tmp_path, db, monkeypatch):
        f = agent_dir(tmp_path) / "a.jsonl"
        f.write_text(line("u1", "m1", out=5) + "\n")
        real, late = token_harvester.harvest_file, [line("u2", "m2", out=80, rid="req_2") + "\n"]

        def read(path, processed_lines=0, **kw):
            records = real(path, processed_lines, **kw)
            if late:
                with f.open("a") as fh:
                    fh.write(late.pop())
            return records

        monkeypatch.setattr(token_harvester, "harvest_file", read)
        await harvest(db, tmp_path)
        assert len(await rows(db)) == 1
        os.utime(f, (1, 1))  # the write moved the mtime; coarse clocks may not show it
        await harvest(db, tmp_path)
        assert [r.output_tokens for r in await rows(db)] == [5, 80]

    async def test_a_line_still_being_written_is_read_next_time(self, tmp_path, db):
        f = agent_dir(tmp_path) / "a.jsonl"
        whole = line("u2", "m2", out=80, rid="req_2")
        f.write_text(line("u1", "m1", out=5) + "\n" + whole[:40])
        await harvest(db, tmp_path)
        f.write_text(line("u1", "m1", out=5) + "\n" + whole + "\n")
        await harvest(db, tmp_path)
        assert [r.output_tokens for r in await rows(db)] == [5, 80]

    async def test_a_line_without_message_id_is_booked_by_uuid_as_before(self, tmp_path, db):
        f = agent_dir(tmp_path) / "a.jsonl"
        f.write_text(line("u1", None, out=5, with_id=False) + "\n" + line("u2", None, out=6, with_id=False) + "\n")
        await harvest(db, tmp_path)
        rs = await rows(db)
        assert len(rs) == 2 and all(r.message_id is None for r in rs)

    async def test_an_old_row_without_message_id_is_adopted_not_doubled(self, tmp_path, db):
        """Rows booked before the column existed carry no message_id. The same
        answer read again must find and raise that row, not add a second."""
        db.add(ModelUsageEvent(id=uuid.uuid4(), harness="cli-bridge", model="claude-sonnet-4-6",
                               session_id="s1", message_uuid="u1", input_tokens=10, output_tokens=5,
                               cache_read_tokens=100, cache_write_tokens=5, cost_usd=0.0,
                               ts=datetime(2026, 6, 1, 10, tzinfo=timezone.utc), source_file="/x/a.jsonl"))
        await db.commit()
        f = agent_dir(tmp_path) / "a.jsonl"
        f.write_text(line("u1", "m1", out=5) + "\n" + line("u2", "m1", out=80) + "\n")
        await harvest(db, tmp_path)
        (row,) = await rows(db)
        assert row.message_uuid == "u1" and row.output_tokens == 80 and row.message_id == "m1|req_1"

    async def test_a_line_removed_by_the_cleanup_is_not_booked_again(self, tmp_path, db):
        db.add(ModelUsageRemoved(id=uuid.uuid4(), harness="cli-bridge", model="claude-sonnet-4-6",
                                 session_id="s1", message_uuid="gone", input_tokens=1, output_tokens=1,
                                 cache_read_tokens=0, cache_write_tokens=0,
                                 ts=datetime(2026, 6, 1, tzinfo=timezone.utc), source_file="/x",
                                 removed_at=datetime(2026, 12, 28, tzinfo=timezone.utc), reason="window", kept_id=uuid.uuid4()))
        await db.commit()
        f = agent_dir(tmp_path) / "a.jsonl"
        f.write_text(line("gone", None, out=1, with_id=False) + "\n" + line("kept", None, out=2, with_id=False) + "\n")
        await harvest(db, tmp_path)
        assert [r.message_uuid for r in await rows(db)] == ["kept"]

    async def test_omp_lines_are_untouched(self, tmp_path, db):
        d = tmp_path / "agents" / "beta" / "omp-sessions" / "x"
        d.mkdir(parents=True)
        omp = lambda i, rid: json.dumps({"type": "message", "id": i, "timestamp": "2026-07-15T16:29:37.102Z",
                                        "message": {"role": "assistant", "model": "q", "responseId": rid,
                                                    "usage": {"input": 5, "output": 3, "cacheRead": 0, "cacheWrite": 0}}})
        (d / "2026-07-15T16-29-37_00000000-0000-0000-0000-000000000001.jsonl").write_text(
            omp("aa", "chatcmpl-1") + "\n" + omp("aa", "chatcmpl-2") + "\n")
        await harvest(db, tmp_path)
        rs = await rows(db)
        assert len(rs) == 2 and all(r.message_id is None for r in rs)
