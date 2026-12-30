"""Postgres-only: two real connections, row lock, advisory lock, FK gone."""
from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime

import pytest
from app.models.model_usage import ModelUsageEvent
from app.models.task import Task
from app.services import usage_backfill
from app.services.token_harvester import message_key
from sqlalchemy import delete, text
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from tests.conftest import test_engine
from tests.test_usage_backfill import CWD, OPUS, cline, make_backup, price, row_cost


async def _fresh_session():
    return AsyncSession(test_engine, expire_on_commit=False)


@pytest.mark.postgres
@pytest.mark.asyncio
async def test_advisory_lock_refuses_a_second_run(tmp_path):
    async with test_engine.connect() as holder:
        await holder.execute(text("SELECT pg_advisory_lock(:k)"), {"k": usage_backfill._LOCK_KEY})
        await holder.commit()
        async with await _fresh_session() as s:
            with pytest.raises(usage_backfill.BackfillBusy):
                await usage_backfill.run_backfill(
                    s, agent_base_paths=[], boss_base_paths=[],
                    heads_root=str(tmp_path / "h"), places_root=str(tmp_path / "p"),
                    machine=False,
                )
        await holder.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": usage_backfill._LOCK_KEY})
        await holder.commit()


@pytest.mark.postgres
@pytest.mark.asyncio
async def test_row_lock_blocks_apply_until_the_other_connection_commits(tmp_path):
    ts = datetime(2026, 12, 22, 10, tzinfo=UTC)
    p = price("claude-sonnet-4-*", 3.0, 15.0, 0.3, 3.75, 10.0)
    agents = tmp_path / "agents"
    d = agents / "rex" / "claude-config" / "projects" / "proj"
    d.mkdir(parents=True)
    f = d / "a.jsonl"
    f.write_text(cline("u1", "m1", out=50, ts="2026-12-22T10:00:00Z", cw=10, rid="r1") + "\n")
    async with await _fresh_session() as setup:
        setup.add(p)
        row = ModelUsageEvent(
            id=uuid.uuid4(), harness="cli-bridge", model=OPUS, provider="anthropic",
            session_id="s", message_uuid="u1", message_id=message_key("m1", "r1"),
            input_tokens=10, output_tokens=5, cache_read_tokens=100, cache_write_tokens=10,
            cache_write_1h_tokens=0,
            **row_cost([p], OPUS, ts, 10, 5, 100, 10, 0),
            ts=ts, source_file=str(f), origin="chat",
        )
        setup.add(row)
        await setup.commit()
        row_id = row.id

    async with await _fresh_session() as holder:
        locked = await holder.exec(
            select(ModelUsageEvent).where(ModelUsageEvent.id == row_id).with_for_update()
        )
        assert locked.first() is not None
        async def run():
            async with await _fresh_session() as s:
                return await usage_backfill.run_backfill(
                    s, apply=True, backup=make_backup(tmp_path),
                    agent_base_paths=[str(agents)], boss_base_paths=[],
                    heads_root=str(tmp_path / "h"), places_root=str(tmp_path / "p"),
                    agent_slug_map={}, task_workspace_map={}, machine=False,
                )
        task = asyncio.create_task(run())
        await asyncio.sleep(0.25)
        assert not task.done()
        await holder.commit()
        await asyncio.wait_for(task, timeout=10)
    async with await _fresh_session() as s:
        got = await s.get(ModelUsageEvent, row_id)
        assert got is not None and got.output_tokens == 50


@pytest.mark.postgres
@pytest.mark.asyncio
async def test_foreign_key_gone_during_apply_is_counted_as_skipped(
    tmp_path, monkeypatch, make_board, make_task,
):
    board = await make_board()
    task = await make_task(board.id, workspace_path=CWD)
    p = price("claude-sonnet-4-*", 3.0, 15.0, 0.3, 3.75, 10.0)
    agents = tmp_path / "agents"
    d = agents / "rex" / "claude-config" / "projects" / "proj"
    d.mkdir(parents=True)
    (d / "a.jsonl").write_text(
        cline("u1", "m1", out=20, ts="2026-12-22T10:00:00Z", cw=10, rid="r1") + "\n"
    )
    async with await _fresh_session() as setup:
        setup.add(p)
        await setup.commit()

    real_aggregate = usage_backfill._aggregate
    calls = 0

    async def drop_task(*args, **kwargs):
        nonlocal calls
        result = await real_aggregate(*args, **kwargs)
        calls += 1
        if calls == 1:
            async with await _fresh_session() as other:
                await other.execute(delete(Task).where(Task.id == task.id))
                await other.commit()
        return result

    monkeypatch.setattr(usage_backfill, "_aggregate", drop_task)
    async with await _fresh_session() as s:
        run = await usage_backfill.run_backfill(
            s, apply=True, backup=make_backup(tmp_path),
            agent_base_paths=[str(agents)], boss_base_paths=[],
            heads_root=str(tmp_path / "h"), places_root=str(tmp_path / "p"),
            agent_slug_map={}, task_workspace_map=None, machine=False,
        )
    assert run.applied["inserted"] == 0
    assert run.applied["skipped"] >= 1
