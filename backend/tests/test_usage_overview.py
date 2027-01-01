"""The Insights overview: one answer for the whole page.

``GET /api/v1/intelligence/overview`` (services/usage_overview.py). One
measure everywhere (written tokens), list price never mixed with paid money,
``null`` for unknown, and the numbers add up: sources = days of this week =
models, in both scopes, for cloud and local, tokens and list price.

All data is synthetic.
"""
from __future__ import annotations

import json
import random
import uuid
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from app.models.host import Host
from app.models.model_usage import ModelUsageEvent
from app.models.runtime import Runtime
from app.models.runtime_token import RuntimeTokenCounter, RuntimeTokenHour
from app.models.usage_read import UsageRead
from app.models.voice_live_call import VoiceLiveCall
from app.services import usage_overview, usage_scope

UTC = timezone.utc
ZRH = "Europe/Berlin"
MARKER = "Qx8PrivateTitleZ3"

# Tuesday 2026-12-22, 10:00 UTC — the week began Monday 2026-12-21.
NOW = datetime(2026, 12, 22, 10, 0, tzinfo=UTC)

LOCAL_MODEL = "box-model-a"
LOCAL_ELSEWHERE = "box-model-b"  # served by a box whose counter is never read
CLOUD_MODEL = "cloud-model-x"


def _row(ts: datetime, *, origin: str = "chat", model: str = CLOUD_MODEL, out: int = 10,
         inp: int = 1, cache_read: int = 0, cache_write: int = 0, cost: float | None = 0.5,
         locality: str | None = None, harness: str = "cli-bridge", source_file: str = "f",
         session_id: str = "s", box: uuid.UUID | None = None) -> ModelUsageEvent:
    return ModelUsageEvent(
        harness=harness, model=model, session_id=session_id, message_uuid=uuid.uuid4().hex,
        input_tokens=inp, output_tokens=out, cache_read_tokens=cache_read,
        cache_write_tokens=cache_write, cost_usd=cost, ts=ts, source_file=source_file,
        origin=origin, locality=locality, box_host_id=box,
    )


async def _boxes(session, *, first_seen: datetime, host_enabled: bool = True,
                 runtime_enabled: bool = True, read_at: datetime | None = None) -> uuid.UUID:
    """One box with a read counter serving LOCAL_MODEL, one without serving LOCAL_ELSEWHERE."""
    read = Host(slug="box-read", display_name="Box read", kind="agent", enabled=host_enabled)
    other = Host(slug="box-other", display_name="Box other", kind="agent")
    session.add_all([read, other])
    await session.flush()
    session.add_all([
        Runtime(slug="rt-a", display_name="A", runtime_type="openai_compatible",
                endpoint="http://box-a.invalid:8000/v1", model_identifier=LOCAL_MODEL,
                host_id=read.id, enabled=runtime_enabled),
        Runtime(slug="rt-b", display_name="B", runtime_type="openai_compatible",
                endpoint="http://box-b.invalid:8000/v1", model_identifier=LOCAL_ELSEWHERE,
                host_id=other.id),
        Runtime(slug="rt-cloud", display_name="C", runtime_type="anthropic",
                endpoint="https://cloud.invalid", model_identifier=CLOUD_MODEL),
        RuntimeTokenCounter(host_id=read.id, engine="vllm", first_seen_at=first_seen,
                            updated_at=read_at or NOW),
    ])
    await session.commit()
    return read.id


async def _other(session) -> uuid.UUID:
    from sqlmodel import select

    return (await session.exec(select(Host.id).where(Host.slug == "box-other"))).one()


def _hour(session, host_id, at: datetime, generated: int, prompt: int = 0) -> None:
    session.add(RuntimeTokenHour(host_id=host_id, engine="vllm", hour=at, prompt_tokens=prompt,
                                 cached_tokens=0, generated_tokens=generated))


async def _overview(session, scope: str = "argyelan", **kw) -> dict:
    kw.setdefault("now", NOW)
    kw.setdefault("tz", "UTC")
    return await usage_overview.compute_overview(session, scope=scope, **kw)


def _source(ov: dict, sid: str) -> dict | None:
    return next((s for s in ov["sources"] if s["id"] == sid), None)


def _add_known(a, b):
    return None if a is None and b is None else (a or 0) + (b or 0)


# ── scope ─────────────────────────────────────────────────────────────────


async def test_scope_argyelan_leaves_the_terminal_out(session):
    session.add_all([
        _row(NOW - timedelta(hours=1), origin="chat", out=7),
        _row(NOW - timedelta(hours=1), origin="terminal", out=100),
        _row(NOW - timedelta(hours=1), origin="service", out=3),
    ])
    await session.commit()

    narrow = await _overview(session, "argyelan")
    assert narrow["scope"] == "argyelan"
    assert {s["id"] for s in narrow["sources"]} == {"chats", "services"}
    assert narrow["days"][-1]["cloud"]["tokens"] == 10

    wide = await _overview(session, "machine")
    assert wide["scope"] == "machine"
    assert _source(wide, "terminal")["cloud"]["tokens"] == 100
    assert wide["days"][-1]["cloud"]["tokens"] == 110


async def test_tokens_are_the_written_ones_list_price_counts_everything(session):
    session.add(_row(NOW - timedelta(hours=1), out=10, inp=1000, cache_read=5000, cost=2.25))
    await session.commit()
    ov = await _overview(session)
    assert ov["days"][-1]["cloud"] == {"tokens": 10, "list_usd": 2.25}
    assert ov["models"] == [{"model": CLOUD_MODEL, "name": None, "where": "cloud",
                             "tokens": 10, "list_usd": 2.25}]


async def test_no_price_is_null_and_part_price_is_the_known_part(session):
    session.add(_row(NOW - timedelta(hours=1), model="unpriced-model", cost=None, out=4))
    await session.commit()
    ov = await _overview(session)
    assert ov["days"][-1]["cloud"] == {"tokens": 4, "list_usd": None}
    assert ov["days"][0]["cloud"] == {"tokens": 0, "list_usd": None}
    assert _source(ov, "chats")["cloud"]["list_usd"] is None
    assert ov["models"][0]["list_usd"] is None

    session.add(_row(NOW - timedelta(hours=1), cost=1.5, out=6))
    await session.commit()
    ov = await _overview(session)
    assert ov["days"][-1]["cloud"] == {"tokens": 10, "list_usd": 1.5}


async def test_window_every_day_oldest_first_and_running_week_last(session):
    ov = await _overview(session, days=10, weeks=3, tz=ZRH)
    dates = [d["date"] for d in ov["days"]]
    assert len(dates) == 10 and dates[-1] == "2026-12-22" and dates == sorted(dates)
    assert [w["week"] for w in ov["weeks"]] == ["2026-W50", "2026-W51", "2026-W52"]
    assert ov["weeks"][-1]["week_start"] == "2026-12-21"
    assert ov["tz"] == ZRH


async def test_days_end_at_midnight_in_the_asked_zone(session):
    # 23:30 UTC on the 21st is already the 22nd in Berlin.
    session.add(_row(datetime(2026, 12, 21, 23, 30, tzinfo=UTC), out=5))
    await session.commit()
    utc = {d["date"]: d["cloud"]["tokens"] for d in (await _overview(session))["days"]}
    zrh = {d["date"]: d["cloud"]["tokens"] for d in (await _overview(session, tz=ZRH))["days"]}
    assert utc["2026-12-21"] == 5 and utc["2026-12-22"] == 0
    assert zrh["2026-12-22"] == 5 and zrh["2026-12-21"] == 0


async def test_an_unknown_zone_is_refused(session):
    with pytest.raises(ValueError):
        await _overview(session, tz="Mars/Olympus")


# ── boxes ─────────────────────────────────────────────────────────────────


async def test_boxes_are_the_counter_minus_every_local_row_per_hour(session):
    host = await _boxes(session, first_seen=NOW - timedelta(days=30))
    h = datetime(2026, 12, 22, 8, tzinfo=UTC)
    _hour(session, host, h, generated=1000)
    session.add_all([
        _row(h + timedelta(minutes=5), origin="chat", model=LOCAL_MODEL, out=100, cost=0.0, box=host),
        _row(h + timedelta(minutes=6), origin="terminal", model=LOCAL_MODEL, out=200, cost=0.0, box=host),
        _row(h + timedelta(minutes=7), origin="service", model=LOCAL_MODEL, out=50, cost=0.0, box=host),
        # ran on the box without a counter: never taken from this box
        _row(h + timedelta(minutes=8), origin="chat", model=LOCAL_ELSEWHERE, out=70, cost=0.0,
             box=await _other(session)),
    ])
    await session.commit()

    wide = await _overview(session, "machine")
    assert _source(wide, "boxes")["local"] == {"tokens": 650, "list_usd": None}
    assert _source(wide, "boxes")["cloud"]["tokens"] == 0
    # The local day holds each answer once: rows + what only the box saw.
    assert wide["days"][-1]["local"]["tokens"] == 100 + 200 + 50 + 70 + 650

    # Argyelan scope still subtracts the terminal rows, but shows no boxes.
    narrow = await _overview(session, "argyelan")
    assert _source(narrow, "boxes") is None
    assert narrow["days"][-1]["local"]["tokens"] == 100 + 50 + 70


async def test_boxes_never_below_zero(session):
    host = await _boxes(session, first_seen=NOW - timedelta(days=30))
    h = datetime(2026, 12, 22, 3, tzinfo=UTC)
    _hour(session, host, h, generated=10)
    session.add(_row(h + timedelta(minutes=1), model=LOCAL_MODEL, out=500, cost=0.0, box=host))
    await session.commit()
    assert _source(await _overview(session, "machine"), "boxes")["local"]["tokens"] == 0


async def test_an_answer_across_the_hour_edge_counts_once(session):
    """Row booked at 08:59, box reading of it booked at 09:00 (and the other
    way round): neighbouring hours net out, nothing is counted twice."""
    host = await _boxes(session, first_seen=NOW - timedelta(days=30))
    _hour(session, host, datetime(2026, 12, 22, 9, tzinfo=UTC), generated=300)
    session.add(_row(datetime(2026, 12, 22, 8, 59, tzinfo=UTC), model=LOCAL_MODEL, out=300, cost=0.0, box=host))
    _hour(session, host, datetime(2026, 12, 22, 4, tzinfo=UTC), generated=80)
    session.add(_row(datetime(2026, 12, 22, 5, 1, tzinfo=UTC), model=LOCAL_MODEL, out=80, cost=0.0, box=host))
    await session.commit()
    assert _source(await _overview(session, "machine"), "boxes")["local"]["tokens"] == 0


async def test_a_deficit_does_not_eat_later_hours(session):
    host = await _boxes(session, first_seen=NOW - timedelta(days=30))
    session.add(_row(datetime(2026, 12, 22, 1, 30, tzinfo=UTC), model=LOCAL_MODEL, out=500, cost=0.0, box=host))
    _hour(session, host, datetime(2026, 12, 22, 5, tzinfo=UTC), generated=40)
    await session.commit()
    assert _source(await _overview(session, "machine"), "boxes")["local"]["tokens"] == 40


async def test_rows_before_the_first_box_reading_are_not_taken_from_it(session):
    host = await _boxes(session, first_seen=datetime(2026, 12, 22, 6, 30, tzinfo=UTC))
    session.add(_row(datetime(2026, 12, 22, 5, 50, tzinfo=UTC), model=LOCAL_MODEL, out=60, cost=0.0, box=host))
    _hour(session, host, datetime(2026, 12, 22, 6, tzinfo=UTC), generated=100)
    await session.commit()
    assert _source(await _overview(session, "machine"), "boxes")["local"]["tokens"] == 100


async def test_an_hour_partly_switched_off_eats_no_later_hour(session):
    """Off 07:00-07:50, Argyelan's rows of that time on the box, on again at
    07:50: the box counted only the last ten minutes of 07:00. Its rows above
    that count are not the box's spill into 08:00 and are dropped."""
    host = await _boxes(session, first_seen=NOW - timedelta(days=30))
    session.add(RuntimeTokenHour(host_id=host, engine="vllm", hour=datetime(2026, 12, 22, 7, tzinfo=UTC),
                                 prompt_tokens=0, cached_tokens=0, generated_tokens=100, uncounted=True))
    _hour(session, host, datetime(2026, 12, 22, 8, tzinfo=UTC), generated=100)
    session.add(_row(datetime(2026, 12, 22, 7, 20, tzinfo=UTC), model=LOCAL_MODEL, out=3000, cost=0.0, box=host))
    await session.commit()
    assert _source(await _overview(session, "machine"), "boxes")["local"]["tokens"] == 100


async def test_rows_before_the_first_reading_in_its_own_hour_eat_no_later_hour(session):
    host = await _boxes(session, first_seen=datetime(2026, 12, 22, 7, 50, tzinfo=UTC))
    _hour(session, host, datetime(2026, 12, 22, 7, tzinfo=UTC), generated=100)
    _hour(session, host, datetime(2026, 12, 22, 8, tzinfo=UTC), generated=100)
    session.add(_row(datetime(2026, 12, 22, 7, 20, tzinfo=UTC), model=LOCAL_MODEL, out=3000, cost=0.0, box=host))
    await session.commit()
    assert _source(await _overview(session, "machine"), "boxes")["local"]["tokens"] == 100


@pytest.mark.parametrize("box,rows,cut,want", [
    ([100, 100], [3000, 0], [True, False], [0, 100]),     # the cut hour carries nothing on
    ([100, 100], [0, 3000], [False, True], [100, 0]),     # nor takes anything back
    ([100, 100], [3000, 0], [False, False], [0, 0]),      # a counted hour still does
])
def test_a_partly_counted_hours_shortfall_is_dropped(box, rows, cut, want):
    assert usage_overview.net_hours(box, rows, cut) == want


async def test_a_row_of_a_model_no_runtime_serves_now_is_placed_by_the_box_ledger(session):
    """The box switched recipes between the answer and the placement: the box
    ledger booked that hour under the row's model, so that box served it."""
    from sqlmodel import select

    host = await _boxes(session, first_seen=NOW - timedelta(days=30))
    h = datetime(2026, 12, 22, 8, tzinfo=UTC)
    _box_hour(session, host, h, model="Org/Old-Recipe", generated=50)
    _box_hour(session, await _other(session), h, model="other-recipe", generated=50)
    r = _row(h + timedelta(minutes=5), model="old-recipe", cost=0.0)
    gone = _row(h + timedelta(minutes=5), model="never-on-a-box", cost=0.0)
    session.add_all([r, gone])
    await session.commit()
    await usage_scope.place_boxes(session, since=NOW - timedelta(days=1))
    got = dict((await session.exec(select(ModelUsageEvent.id, ModelUsageEvent.box_host_id))).all())
    assert got == {r.id: host, gone.id: None}


async def test_a_model_two_boxes_booked_in_that_hour_gets_no_box(session):
    from sqlmodel import select

    host = await _boxes(session, first_seen=NOW - timedelta(days=30))
    h = datetime(2026, 12, 22, 8, tzinfo=UTC)
    _box_hour(session, host, h, model="old-recipe", generated=50)
    _box_hour(session, await _other(session), h, model="old-recipe", generated=50)
    session.add(_row(h + timedelta(minutes=5), model="old-recipe", cost=0.0))
    await session.commit()
    await usage_scope.place_boxes(session, since=NOW - timedelta(days=1))
    assert (await session.exec(select(ModelUsageEvent.box_host_id))).one() is None


async def test_a_model_a_runtime_still_serves_is_decided_by_the_runtimes_alone(session):
    """Also on a cloud runtime: where it ran cannot be known, whatever a box booked."""
    from sqlmodel import select

    host = await _boxes(session, first_seen=NOW - timedelta(days=30))
    h = datetime(2026, 12, 22, 8, tzinfo=UTC)
    _box_hour(session, host, h, model=CLOUD_MODEL, generated=50)
    _box_hour(session, host, h, model="old-recipe", generated=50)
    cloud = _row(h + timedelta(minutes=5), model=CLOUD_MODEL, cost=0.0)
    old = _row(h + timedelta(minutes=6), model="old-recipe", cost=0.0)  # the same hour is looked up
    session.add_all([cloud, old])
    await session.commit()
    await usage_scope.place_boxes(session, since=NOW - timedelta(days=1))
    got = dict((await session.exec(select(ModelUsageEvent.id, ModelUsageEvent.box_host_id))).all())
    assert got == {cloud.id: None, old.id: host}


async def test_head_runs_alone_are_a_reading_of_the_chats(session, tmp_path):
    from app.services.token_harvester import run_harvest

    (tmp_path / "heads").mkdir()
    await run_harvest(session, machine=False, agent_base_paths=[str(tmp_path / "no-agents")], boss_base_paths=[],
                      grok_log_path=str(tmp_path / "g"), hermes_state_db_path=str(tmp_path / "h"),
                      heads_root=str(tmp_path / "heads"), agent_slug_map={}, task_workspace_map={})
    assert (await session.get(UsageRead, "chats")) is not None
    # Neither folder there: no reading.
    session.expire_all()
    await session.delete(await session.get(UsageRead, "chats"))
    await session.commit()
    await run_harvest(session, machine=False, agent_base_paths=[str(tmp_path / "no-agents")], boss_base_paths=[],
                      grok_log_path=str(tmp_path / "g"), hermes_state_db_path=str(tmp_path / "h"),
                      heads_root=str(tmp_path / "no-heads"), agent_slug_map={}, task_workspace_map={})
    assert (await session.get(UsageRead, "chats")) is None


@pytest.mark.parametrize("box,rows,want", [
    ([0, 60, 60, 60], [100, 60, 60, 0], [0, 0, 0, 60]),   # an inherited shortfall goes no further
    ([0, 300], [300, 0], [0, 0]),                         # row 08:59, box reading 09:00
    ([80, 0], [0, 80], [0, 0]),                           # box read before the row was written
    ([0] + [60] * 20 + [60], [100] + [60] * 20 + [0], [0] * 21 + [60]),
    ([10], [500], [0]),
])
def test_an_hours_own_shortfall_is_used_once(box, rows, want):
    assert usage_overview.net_hours(box, rows) == want


async def test_a_later_change_to_a_runtime_changes_nothing_in_the_past(session):
    from sqlmodel import select

    host = await _boxes(session, first_seen=NOW - timedelta(days=30))
    h = datetime(2026, 12, 22, 8, tzinfo=UTC)
    _hour(session, host, h, generated=1000)
    session.add(_row(h + timedelta(minutes=5), model=LOCAL_MODEL, out=1000, cost=0.0))
    await session.commit()
    await usage_scope.place_boxes(session, since=NOW - timedelta(days=1))
    before = await _overview(session, "machine")
    assert _source(before, "boxes")["local"]["tokens"] == 0
    assert before["days"][-1] == {"date": "2026-12-22", "cloud": {"tokens": 0, "list_usd": None},
                                  "local": {"tokens": 1000, "list_usd": None}}  # stored 0: no list price

    rt = (await session.exec(select(Runtime).where(Runtime.slug == "rt-a"))).one()
    rt.model_identifier = "something-else"                  # id replaced in place
    session.add(Runtime(slug="rt-cloud-a", display_name="C2", runtime_type="anthropic",
                        endpoint="https://cloud.invalid", model_identifier=LOCAL_MODEL))
    await session.commit()
    assert (await _overview(session, "machine"))["days"][-1] == before["days"][-1]
    rt.host_id = await _other(session)                       # moved to another box
    await session.commit()
    assert (await _overview(session, "machine"))["days"][-1] == before["days"][-1]
    await session.delete(rt)                                 # deleted
    await session.commit()
    after = await _overview(session, "machine")
    assert after["days"][-1] == before["days"][-1]
    assert _source(after, "boxes")["local"]["tokens"] == 0


async def test_a_row_gets_the_one_box_that_serves_its_model(session):
    from sqlmodel import select

    host = await _boxes(session, first_seen=NOW - timedelta(days=30), runtime_enabled=False)
    other = await _other(session)
    session.add_all([
        Runtime(slug="rt-twice", display_name="T", runtime_type="openai_compatible",
                endpoint="http://t.invalid/v1", model_identifier="on-two-boxes", host_id=host),
        Runtime(slug="rt-twice-2", display_name="T2", runtime_type="openai_compatible",
                endpoint="http://t2.invalid/v1", model_identifier="on-two-boxes", host_id=other),
        Runtime(slug="rt-also-cloud", display_name="A", runtime_type="openai_compatible",
                endpoint="http://a.invalid/v1", model_identifier="also-in-the-cloud", host_id=host),
        Runtime(slug="rt-also-cloud-2", display_name="A2", runtime_type="anthropic",
                endpoint="https://c.invalid", model_identifier="also-in-the-cloud"),
    ])
    rows = {
        "plain": _row(NOW, model=LOCAL_MODEL),                 # the runtime is disabled: still its box
        "spelled": _row(NOW, model="Some-Org/BOX-Model-A"),
        "booked-cloud": _row(NOW, model=LOCAL_MODEL, locality="cloud"),
        "two": _row(NOW, model="on-two-boxes"),
        "cloud-too": _row(NOW, model="also-in-the-cloud"),
        "cloud": _row(NOW, model=CLOUD_MODEL),
        "old": _row(NOW, model=LOCAL_MODEL),
        "placed": _row(NOW, model=LOCAL_MODEL, box=other),
    }
    session.add_all(rows.values())
    await session.commit()
    rows["old"].harvested_at = NOW - timedelta(days=3)
    await session.commit()
    assert await usage_scope.place_boxes(session, since=NOW - timedelta(days=1)) == 2
    got = {name: (await session.exec(select(ModelUsageEvent.box_host_id)
                                     .where(ModelUsageEvent.id == r.id))).one()
           for name, r in rows.items()}
    assert got == {"plain": host, "spelled": host, "booked-cloud": None, "two": None,
                   "cloud-too": None, "cloud": None, "old": None, "placed": other}


async def test_an_enabled_runtime_wins_over_a_disabled_one(session):
    """Moved by a new entry, the old one left disabled: the model is on two
    boxes, but only one is on."""
    from sqlmodel import select

    host = await _boxes(session, first_seen=NOW - timedelta(days=30), runtime_enabled=False)
    other = await _other(session)
    session.add(Runtime(slug="rt-a-new", display_name="A2", runtime_type="openai_compatible",
                        endpoint="http://a2.invalid/v1", model_identifier=LOCAL_MODEL, host_id=other))
    session.add(Runtime(slug="rt-only-off", display_name="O", runtime_type="openai_compatible",
                        endpoint="http://o.invalid/v1", model_identifier="only-off", host_id=host,
                        enabled=False))
    a, b = _row(NOW, model=LOCAL_MODEL), _row(NOW, model="only-off")
    session.add_all([a, b])
    await session.commit()
    await usage_scope.place_boxes(session, since=NOW - timedelta(days=1))
    get = lambda r: session.exec(select(ModelUsageEvent.box_host_id).where(ModelUsageEvent.id == r.id))
    assert (await get(a)).one() == other
    assert (await get(b)).one() == host  # no enabled runtime places it: the disabled one does


async def test_only_rows_booked_as_local_get_a_box(session):
    from sqlmodel import select

    host = await _boxes(session, first_seen=NOW - timedelta(days=30))
    rows = {
        "vendor": _row(NOW, model="vendor/" + LOCAL_MODEL),
        "local": _row(NOW, model="org/" + LOCAL_MODEL),
        "booked-local": _row(NOW, model=LOCAL_MODEL, locality="local"),
    }
    rows["vendor"].provider = "openrouter"
    rows["local"].provider = "mc-openai"
    rows["booked-local"].provider = "anthropic"
    session.add_all(rows.values())
    await session.commit()
    await usage_scope.place_boxes(session, since=NOW - timedelta(days=1))
    got = {n: (await session.exec(select(ModelUsageEvent.box_host_id).where(ModelUsageEvent.id == r.id))).one()
           for n, r in rows.items()}
    assert got == {"vendor": None, "local": host, "booked-local": host}


async def test_local_rows_left_without_a_box_are_reported(session, caplog):
    await _boxes(session, first_seen=NOW - timedelta(days=30))
    other = await _other(session)
    session.add(Runtime(slug="rt-a-twice", display_name="A2", runtime_type="openai_compatible",
                        endpoint="http://a2.invalid/v1", model_identifier=LOCAL_MODEL, host_id=other))
    cloud = _row(NOW, model="vendor/" + LOCAL_MODEL)
    cloud.provider = "openrouter"
    session.add_all([_row(NOW, model="nobody-serves-this", locality="local"),
                     _row(NOW, model=LOCAL_MODEL), cloud])  # booked local, on a box, two boxes
    await session.commit()
    with caplog.at_level("WARNING", logger="app.services.usage_scope"):
        await usage_scope.place_boxes(session, since=NOW - timedelta(days=1))
    text = "\n".join(m.getMessage() for m in caplog.records)
    assert "2 local row" in text and "nobody-serves-this" not in text


async def test_a_box_model_from_an_unknown_provider_is_warned_not_dropped(session, caplog):
    """A provider name that is neither local nor a known cloud gets no box
    (it cannot be told), but it is counted in the warning when its model is
    on a box: it would otherwise count twice in silence."""
    from sqlmodel import select

    host = await _boxes(session, first_seen=NOW - timedelta(days=30))
    rows = {p: _row(NOW, model=LOCAL_MODEL) for p in ("lm-studio", "some-new-engine", "anthropic")}
    for p, r in rows.items():
        r.provider = p
    session.add_all(rows.values())
    await session.commit()
    with caplog.at_level("WARNING", logger="app.services.usage_scope"):
        await usage_scope.place_boxes(session, since=NOW - timedelta(days=1))
    got = {p: (await session.exec(select(ModelUsageEvent.box_host_id).where(ModelUsageEvent.id == r.id))).one()
           for p, r in rows.items()}
    assert got == {"lm-studio": host, "some-new-engine": None, "anthropic": None}
    assert "1 local row" in "\n".join(m.getMessage() for m in caplog.records)


def test_the_provider_lists_are_the_same_in_the_code_and_the_migration():
    import ast
    from pathlib import Path

    src = (Path(__file__).parents[1] / "alembic/versions/0253_usage_reads.py").read_text()
    tree = ast.parse(src)
    lists = {t.id: ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign)
             for t in n.targets if isinstance(t, ast.Name) and t.id in ("_LOCAL",)}
    in_migration = {x.strip().strip("'") for x in lists["_LOCAL"].split(",")}
    assert in_migration == set(usage_scope.LOCAL_PROVIDERS)


async def test_the_terminal_without_chats_follows_the_harvest_rhythm(session):
    """No agent folder, so the chats are never read: the terminal is judged by
    the pass itself (the "placed" mark is set on every pass)."""
    session.add(_read("placed", NOW, PASS, PASS, PASS))
    session.add(_read("terminal", NOW - timedelta(days=10)))
    assert _source(await _overview(session, "machine"), "terminal")["stale"] is True


async def test_bench_rows_get_their_box_when_booked(session):
    host = await _boxes(session, first_seen=NOW - timedelta(days=30))
    assert await usage_scope.box_for(session, LOCAL_MODEL, provider="vllm", locality=None) == host
    assert await usage_scope.box_for(session, LOCAL_MODEL, provider="openrouter", locality=None) is None
    assert await usage_scope.box_for(session, CLOUD_MODEL, provider="vllm", locality=None) is None


def _bench_writers():
    import inspect

    from app.verticals.bench_studio import orchestrator, w1_runner

    return inspect.getsource(w1_runner) + inspect.getsource(orchestrator)


def test_every_bench_writer_places_its_row():
    src = _bench_writers()
    assert src.count("ModelUsageEvent(") == src.count("box_host_id=await usage_scope.box_for(")


async def _harvest_empty(session, tmp_path):
    from app.services.token_harvester import run_harvest

    (tmp_path / "agents").mkdir(exist_ok=True)
    await run_harvest(session, machine=False, agent_base_paths=[str(tmp_path / "agents")], boss_base_paths=[],
                      grok_log_path=str(tmp_path / "g"), hermes_state_db_path=str(tmp_path / "h"),
                      heads_root=str(tmp_path / "heads"), agent_slug_map={}, task_workspace_map={})


async def test_the_harvest_places_everything_since_the_last_placement(session, tmp_path):
    from sqlmodel import select

    host = await _boxes(session, first_seen=NOW - timedelta(days=30))
    session.add(UsageRead(reader="placed", measured_at=datetime.now(UTC) - timedelta(hours=5)))
    r = _row(NOW, model=LOCAL_MODEL)
    session.add(r)
    await session.commit()
    r.harvested_at = datetime.now(UTC) - timedelta(hours=4)  # booked between two passes
    await session.commit()
    await _harvest_empty(session, tmp_path)
    assert (await session.exec(select(ModelUsageEvent.box_host_id).where(ModelUsageEvent.id == r.id))).one() == host


async def test_a_failed_placement_sets_no_mark(session, tmp_path, monkeypatch):
    before = datetime.now(UTC) - timedelta(hours=5)
    session.add(UsageRead(reader="placed", measured_at=before))
    await session.commit()

    async def broken(*a, **k):
        raise RuntimeError("database gone")

    monkeypatch.setattr(usage_scope, "place_boxes", broken)
    await _harvest_empty(session, tmp_path)
    session.expire_all()
    mark = await session.get(UsageRead, "placed")
    assert usage_overview._as_dt(mark.measured_at) == before


async def test_the_harvest_places_its_rows(session, tmp_path):
    from sqlmodel import select

    from app.services.token_harvester import run_harvest

    host = await _boxes(session, first_seen=NOW - timedelta(days=30))
    path = tmp_path / "agents" / "rex" / "claude-config" / "projects" / "p" / "a.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({
        "type": "assistant", "uuid": "line-1", "sessionId": "s", "timestamp": "2026-12-22T09:00:00.000Z",
        "cwd": "/w", "message": {"id": "m1", "role": "assistant", "model": LOCAL_MODEL,
                                 "usage": {"input_tokens": 1, "output_tokens": 7}},
    }) + "\n")
    await run_harvest(session, machine=False, agent_base_paths=[str(tmp_path / "agents")],
                      boss_base_paths=[], grok_log_path=str(tmp_path / "g"),
                      hermes_state_db_path=str(tmp_path / "h"), heads_root=str(tmp_path / "heads"),
                      agent_slug_map={}, task_workspace_map={})
    assert (await session.exec(select(ModelUsageEvent.box_host_id))).one() == host


async def test_place_chat_work_is_counted_once_under_chats_not_boxes(session, tmp_path):
    """A chat's own place (ADR-121) is Argyelan's own chat traffic; where a local
    box served the model the row is taken from that box's count (ADR-126), once."""
    from app.models.chat_place import ChatPlace
    from app.services.token_harvester import run_harvest
    from tests.test_token_harvester import _make_omp_line

    host = await _boxes(session, first_seen=NOW - timedelta(days=30))
    place_id = uuid.uuid4()
    session.add(ChatPlace(id=place_id))
    await session.commit()
    folder = tmp_path / "places" / str(place_id) / "omp" / "--workspace--"
    folder.mkdir(parents=True)
    sid = uuid.uuid4()
    (folder / f"2026-12-22T09-00-00-000Z_{sid}.jsonl").write_text(
        _make_omp_line(short_id="place-1", timestamp="2026-12-22T09:00:00.000Z",
                       model=LOCAL_MODEL, provider="mc-openai", input_tokens=100,
                       output_tokens=7) + "\n")
    h = datetime(2026, 12, 22, 9, tzinfo=UTC)
    _box_hour(session, host, h, model=LOCAL_MODEL, generated=7)
    await session.commit()

    await run_harvest(session, machine=False, agent_base_paths=[str(tmp_path / "no-agents")],
                      boss_base_paths=[], grok_log_path=str(tmp_path / "g"),
                      hermes_state_db_path=str(tmp_path / "h"), heads_root=str(tmp_path / "no-heads"),
                      places_root=str(tmp_path / "places"), agent_slug_map={}, task_workspace_map={})

    ov = await _overview(session, "machine")
    assert _source(ov, "chats")["local"]["tokens"] == 7
    assert (_source(ov, "boxes")["local"]["tokens"] or 0) == 0
    argyelan = await _overview(session, "argyelan")
    assert _source(argyelan, "chats")["local"]["tokens"] == 7
    assert _source(argyelan, "boxes") is None


async def test_one_spelling_per_model(session):
    session.add_all([
        _row(NOW - timedelta(hours=1), model="Org/Cloud-Model-X", out=3, cost=0.1),
        _row(NOW - timedelta(hours=1), model=CLOUD_MODEL, out=5, cost=0.2),
        _row(NOW - timedelta(hours=1), model="CLOUD-MODEL-X", out=1, cost=None),
    ])
    await session.commit()
    models = (await _overview(session))["models"]
    assert len(models) == 1
    assert models[0]["model"] == CLOUD_MODEL and models[0]["tokens"] == 9
    assert models[0]["list_usd"] == pytest.approx(0.3)


async def test_a_row_dated_in_the_future_is_in_no_day_and_no_week(session):
    session.add(_row(NOW + timedelta(hours=3), out=100))
    session.add(_row(NOW - timedelta(hours=1), out=5))
    await session.commit()
    ov = await _overview(session, tz="UTC")
    assert ov["days"][-1]["cloud"]["tokens"] == 5
    assert ov["weeks"][-1]["cloud"]["tokens"] == 5
    assert _source(ov, "chats")["cloud"]["tokens"] == 5


# ── the sums add up ───────────────────────────────────────────────────────


def _check_invariant(ov: dict, monday: date) -> None:
    week_days = [d for d in ov["days"] if date.fromisoformat(d["date"]) >= monday]
    for side in ("cloud", "local"):
        by_days = sum(d[side]["tokens"] for d in week_days)
        by_sources = sum(s[side]["tokens"] for s in ov["sources"])
        by_models = sum(m["tokens"] for m in ov["models"] if m["where"] == side)
        assert by_days == by_sources == by_models, (side, by_days, by_sources, by_models)
        assert ov["weeks"][-1][side]["tokens"] == by_days

        usd_days = usd_sources = usd_models = None
        for d in week_days:
            usd_days = _add_known(usd_days, d[side]["list_usd"])
        for s in ov["sources"]:
            usd_sources = _add_known(usd_sources, s[side]["list_usd"])
        for m in ov["models"]:
            if m["where"] == side:
                usd_models = _add_known(usd_models, m["list_usd"])
        assert (usd_days is None) == (usd_sources is None) == (usd_models is None), side
        if usd_days is not None:
            assert usd_days == pytest.approx(usd_sources) == pytest.approx(usd_models)
            assert ov["weeks"][-1][side]["list_usd"] == pytest.approx(usd_days)
    service_tokens = sum(s["tokens"] or 0 for s in ov["services"])
    services_source = _source(ov, "services")
    assert service_tokens == (services_source["cloud"]["tokens"] + services_source["local"]["tokens"]
                              if services_source else 0)


# ── box traffic under its model, at its list price ───────────────────────


def _box_hour(session, host_id, at, *, model=LOCAL_MODEL, source="engine", prompt=0, cached=0, generated=0):
    session.add(RuntimeTokenHour(host_id=host_id, engine="vllm", hour=at, model=model, model_source=source,
                                 prompt_tokens=prompt, cached_tokens=cached, generated_tokens=generated))


def _price(session, pattern, *, inp=0.0, out=0.0, cache_read=0.0, since=datetime(2026, 1, 1, tzinfo=UTC)):
    from app.models.model_usage import ModelPrice

    session.add(ModelPrice(model_pattern=pattern, input_per_mtok=inp, output_per_mtok=out,
                           cache_read_per_mtok=cache_read, valid_from=since, priority=50))


async def test_box_traffic_has_its_model_and_its_list_price(session):
    """Fresh, cached and written tokens each priced, the box minus every local
    row on it per field; the rows keep their own cost."""
    host = await _boxes(session, first_seen=NOW - timedelta(days=3))
    at = NOW - timedelta(hours=2)
    _price(session, LOCAL_MODEL, inp=1.0, out=2.0, cache_read=0.1)
    _box_hour(session, host, at, prompt=3_000_000, cached=2_000_000, generated=500_000)
    session.add(_row(at + timedelta(minutes=5), model=LOCAL_MODEL, out=100_000, inp=400_000,
                     cache_read=1_000_000, cost=0.3, box=host))
    await session.commit()
    ov = await _overview(session, "machine")
    boxes = _source(ov, "boxes")
    assert boxes["local"] == {"tokens": 400_000, "list_usd": pytest.approx(0.6 + 0.1 + 0.8)}
    assert boxes["estimate"] is None
    assert [(m["model"], m["where"], m["tokens"]) for m in ov["models"]] == [(LOCAL_MODEL, "local", 500_000)]
    assert ov["models"][0]["list_usd"] == pytest.approx(1.8)
    for scope in ("machine", "argyelan"):
        _check_invariant(await _overview(session, scope), NOW.date() - timedelta(days=NOW.weekday()))


async def test_omp_cache_read_moves_from_box_to_chat_keeping_the_sum(session):
    """Today's omp line: input 717 fresh, cacheRead 304256, output 159.
    Booking the cache read moves price from the box's remainder to the chat;
    chats + box keep the same total."""
    host = await _boxes(session, first_seen=NOW - timedelta(days=3))
    at = NOW - timedelta(hours=2)
    _price(session, LOCAL_MODEL, inp=1.0, out=2.0, cache_read=0.1)
    _box_hour(session, host, at, prompt=717 + 304256, cached=304256, generated=159)
    row = _row(at + timedelta(minutes=5), model=LOCAL_MODEL, out=159, inp=717, cache_read=0,
               cost=(717 * 1.0 + 159 * 2.0) / 1e6, box=host)
    session.add(row)
    await session.commit()

    wrong = await _overview(session, "machine")

    row.cache_read_tokens = 304256
    row.cost_usd = (717 * 1.0 + 304256 * 0.1 + 159 * 2.0) / 1e6
    session.add(row)
    await session.commit()
    right = await _overview(session, "machine")

    def chats_boxes(ov):
        chat = _source(ov, "chats")["local"]
        box = _source(ov, "boxes")["local"]
        return chat, box, chat["tokens"] + box["tokens"], (chat["list_usd"] or 0) + (box["list_usd"] or 0)

    w_chat, w_box, w_tokens, w_usd = chats_boxes(wrong)
    r_chat, r_box, r_tokens, r_usd = chats_boxes(right)
    assert (r_tokens, r_usd) == (w_tokens, pytest.approx(w_usd))
    assert r_chat["list_usd"] > w_chat["list_usd"]
    assert (r_box["list_usd"] or 0) < (w_box["list_usd"] or 0)
    assert r_box["list_usd"] is None  # the box's whole hour was the chat's answer


async def test_a_box_hour_is_priced_at_the_price_valid_then(session):
    host = await _boxes(session, first_seen=NOW - timedelta(days=3))
    _price(session, LOCAL_MODEL, out=2.0)
    _price(session, LOCAL_MODEL, out=4.0, since=NOW - timedelta(hours=1))
    _box_hour(session, host, NOW - timedelta(hours=3), generated=1_000_000)
    _box_hour(session, host, NOW, generated=1_000_000)
    await session.commit()
    assert _source(await _overview(session, "machine"), "boxes")["local"]["list_usd"] == pytest.approx(6.0)


async def test_no_model_or_no_price_is_null_never_zero(session):
    host = await _boxes(session, first_seen=NOW - timedelta(days=3))
    _price(session, "zero-model")  # a stored 0 for a local model: no list price known
    _box_hour(session, host, NOW - timedelta(hours=3), model=None, source=None, generated=1000)
    _box_hour(session, host, NOW - timedelta(hours=2), model="zero-model", generated=200)
    session.add(_row(NOW - timedelta(hours=5), model=LOCAL_MODEL, locality="local", cost=0.0, out=7))
    await session.commit()
    ov = await _overview(session, "machine")
    boxes = _source(ov, "boxes")
    assert boxes["local"] == {"tokens": 1200, "list_usd": None}
    assert boxes["estimate"] == {"inferred_usd": 0.0, "cache_guessed_usd": 0.0, "unpriced_tokens": 1200}
    by = {m["model"]: m for m in ov["models"]}
    assert by["unknown"]["tokens"] == 1000 and by["unknown"]["list_usd"] is None
    assert by["zero-model"]["list_usd"] is None
    assert by[LOCAL_MODEL]["list_usd"] is None  # the chat row's stored 0
    _check_invariant(ov, NOW.date() - timedelta(days=NOW.weekday()))


async def test_an_hour_without_a_cache_counter_takes_the_weeks_ratio(session):
    host = await _boxes(session, first_seen=NOW - timedelta(days=3))
    _price(session, LOCAL_MODEL, inp=1.0, cache_read=0.1)
    _box_hour(session, host, NOW - timedelta(hours=4), prompt=1_000_000, cached=900_000, generated=50)
    _box_hour(session, host, NOW - timedelta(hours=2), prompt=1_000_000, cached=0, generated=100)
    await session.commit()
    boxes = _source(await _overview(session, "machine"), "boxes")
    assert boxes["local"]["list_usd"] == pytest.approx(2 * (0.1 + 0.09))
    assert boxes["estimate"] == {"inferred_usd": 0.0, "cache_guessed_usd": pytest.approx(0.19), "unpriced_tokens": 0}


async def test_a_model_taken_from_the_chats_nearby_is_marked(session):
    host = await _boxes(session, first_seen=NOW - timedelta(days=3))
    _price(session, LOCAL_MODEL, out=1.0)
    _box_hour(session, host, NOW - timedelta(hours=2), source="near", generated=1000)
    _box_hour(session, host, NOW - timedelta(hours=3), source="same_hour", generated=10)
    await session.commit()
    boxes = _source(await _overview(session, "machine"), "boxes")
    assert boxes["local"]["list_usd"] == pytest.approx(1010 / 1e6)
    assert boxes["estimate"] == {"inferred_usd": pytest.approx(1010 / 1e6), "cache_guessed_usd": 0.0,
                                 "unpriced_tokens": 0}


async def test_a_week_without_a_cache_counter_takes_the_nearest_weeks_ratio(session):
    host = await _boxes(session, first_seen=NOW - timedelta(days=30))
    _price(session, LOCAL_MODEL, inp=1.0, cache_read=0.1)
    _box_hour(session, host, NOW - timedelta(days=15), prompt=1_000_000, cached=800_000)  # two weeks back
    _box_hour(session, host, NOW - timedelta(days=8), prompt=1_000_000, cached=900_000)   # last week
    _box_hour(session, host, NOW - timedelta(hours=2), prompt=1_000_000, cached=0)        # this week: none
    await session.commit()
    boxes = _source(await _overview(session, "machine"), "boxes")
    assert boxes["local"]["list_usd"] == pytest.approx(0.1 + 0.09)
    assert boxes["estimate"]["cache_guessed_usd"] == pytest.approx(0.19)


async def test_a_later_week_lends_its_ratio_too(session):
    host = await _boxes(session, first_seen=NOW - timedelta(days=30))
    _price(session, LOCAL_MODEL, inp=1.0, cache_read=0.1)
    _box_hour(session, host, NOW - timedelta(days=8), prompt=1_000_000, cached=0)        # last week: none
    _box_hour(session, host, NOW - timedelta(hours=2), prompt=1_000_000, cached=900_000)  # this week
    await session.commit()
    last_week = (await _overview(session, "machine"))["weeks"][-2]
    assert last_week["local"]["list_usd"] == pytest.approx(0.1 + 0.09)


async def test_a_box_that_never_had_a_cache_counter_has_no_price_not_the_full_one(session):
    host = await _boxes(session, first_seen=NOW - timedelta(days=30))
    _price(session, LOCAL_MODEL, inp=1.0, out=2.0, cache_read=0.1)
    _box_hour(session, host, NOW - timedelta(hours=2), prompt=1_000_000, cached=0, generated=10)
    await session.commit()
    boxes = _source(await _overview(session, "machine"), "boxes")
    assert boxes["local"] == {"tokens": 10, "list_usd": None}
    assert boxes["estimate"] == {"inferred_usd": 0.0, "cache_guessed_usd": 0.0, "unpriced_tokens": 1_000_010}


async def test_rows_are_taken_from_their_own_model_first(session):
    """Model A only through the chats, model B only straight to the box."""
    host = await _boxes(session, first_seen=NOW - timedelta(days=30))
    at = NOW - timedelta(hours=2)
    _price(session, LOCAL_MODEL, out=1.0)
    _price(session, "model-b", out=100.0)
    _box_hour(session, host, at, generated=1_000_000)
    _box_hour(session, host, at, model="model-b", generated=1_000_000)
    session.add(_row(at + timedelta(minutes=1), model=LOCAL_MODEL, out=1_000_000, inp=0, cost=1.0, box=host))
    await session.commit()
    ov = await _overview(session, "machine")
    assert _source(ov, "boxes")["local"] == {"tokens": 1_000_000, "list_usd": pytest.approx(100.0)}
    by = {m["model"]: m for m in ov["models"]}
    assert (by["model-b"]["tokens"], by[LOCAL_MODEL]["tokens"]) == (1_000_000, 1_000_000)


@pytest.mark.parametrize("box_cached, row_fresh, row_cached, usd", [
    (5_000_000, 1_000_000, 9_000_000, None),   # all traffic is the own chat, the cache counted differently
    (9_000_000, 9_000_000, 1_000_000, None),   # prompt used up: a cached rest alone is no money
    (9_000_000, 8_000_000, 1_000_000, 0.006),  # 1 Mio. prompt left: its cached part is at most that
])
async def test_the_prompt_is_netted_as_a_whole_no_money_without_tokens(session, box_cached, row_fresh,
                                                                         row_cached, usd):
    host = await _boxes(session, first_seen=NOW - timedelta(days=30))
    at = NOW - timedelta(hours=2)
    _price(session, LOCAL_MODEL, inp=0.3, out=1.2, cache_read=0.006)
    _box_hour(session, host, at, prompt=10_000_000, cached=box_cached)
    session.add(_row(at + timedelta(minutes=1), model=LOCAL_MODEL, out=0, inp=row_fresh,
                     cache_read=row_cached, cost=0.1, box=host))
    await session.commit()
    boxes = _source(await _overview(session, "machine"), "boxes")
    assert boxes["local"]["tokens"] == 0
    assert boxes["local"]["list_usd"] == (None if usd is None else pytest.approx(usd))


async def test_prompt_only_hours_are_in_the_estimate(session):
    host = await _boxes(session, first_seen=NOW - timedelta(days=30))
    _price(session, LOCAL_MODEL, inp=1.0, cache_read=0.1)
    _box_hour(session, host, NOW - timedelta(hours=3), model=None, source=None, prompt=1_000_000, cached=500_000)
    _box_hour(session, host, NOW - timedelta(hours=2), source="near", prompt=1_000_000, cached=500_000)
    await session.commit()
    boxes = _source(await _overview(session, "machine"), "boxes")
    assert boxes["local"] == {"tokens": 0, "list_usd": pytest.approx(0.5 + 0.05)}
    assert boxes["estimate"] == {"inferred_usd": pytest.approx(0.55), "cache_guessed_usd": 0.0,
                                 "unpriced_tokens": 1_000_000}


@pytest.mark.parametrize("hours, known", [
    ([], None),                                                    # only hours from the chats
    ([(datetime(2026, 12, 21, 6, tzinfo=UTC), "engine")], "2026-12-22"),   # 07:00 Berlin: 21.12. not whole
    ([(datetime(2026, 12, 20, 23, tzinfo=UTC), "engine"),                  # 00:00 Berlin: whole day ...
      (datetime(2026, 12, 21, 8, tzinfo=UTC), "near")], "2026-12-22"),     # ... but one hour from the chats
    ([(datetime(2026, 12, 20, 23, tzinfo=UTC), "engine"),
      (datetime(2026, 12, 21, 9, tzinfo=UTC), "runtime")], "2026-12-21"),
])
async def test_the_answer_says_since_which_full_day_box_models_are_known(session, hours, known):
    """The first whole day (in the asked zone) on which every box hour has a
    model read when booking; nothing more is promised."""
    host = await _boxes(session, first_seen=NOW - timedelta(days=30))
    _box_hour(session, host, NOW - timedelta(days=9), source="near", generated=1)
    for at, source in hours:
        _box_hour(session, host, at, source=source, generated=1)
    await session.commit()
    ov = await _overview(session, "machine", tz=ZRH)
    assert "box_models_measured_since" not in ov
    assert ov["box_models_known_since"] == known
    assert (await _overview(session, "argyelan"))["box_models_known_since"] is None


async def test_no_path_is_shown_as_a_model_name(session):
    host = await _boxes(session, first_seen=NOW - timedelta(days=30))
    _box_hour(session, host, NOW - timedelta(hours=2), model="models/y/" + LOCAL_MODEL, generated=10)
    _box_hour(session, host, NOW - timedelta(hours=3), model="C:\\weights\\m-win", generated=10)
    _box_hour(session, host, NOW - timedelta(hours=4), model="weights\\m-win2", generated=10)
    session.add(_row(NOW - timedelta(hours=1), model="/srv/secret/m-chat", out=10_000, locality="local"))
    await session.commit()
    for scope in ("argyelan", "machine"):
        shown = {m["model"] for m in (await _overview(session, scope))["models"]}
        assert not any("/" in m and m.count("/") > 1 or "\\" in m or m.startswith("/") for m in shown), shown
    shown = {m["model"] for m in (await _overview(session, "machine"))["models"]}
    assert {LOCAL_MODEL, "m-win", "m-win2", "m-chat"} <= shown


async def test_cache_reported_above_the_box_is_dropped_not_moved(session):
    """The rows report more cache than the box for their model: the surplus
    is dropped, never taken from the other model or the next hour."""
    host = await _boxes(session, first_seen=NOW - timedelta(days=30))
    at = NOW - timedelta(hours=2)
    _price(session, LOCAL_MODEL, inp=1.0, cache_read=0.1)
    _price(session, "model-b", inp=1.0, cache_read=0.1)
    _box_hour(session, host, at, prompt=1_000_000, cached=100_000)
    _box_hour(session, host, at, model="model-b", prompt=1_000_000, cached=900_000)
    session.add(_row(at + timedelta(minutes=1), model=LOCAL_MODEL, out=0, inp=0, cache_read=1_000_000,
                     cost=0.1, box=host))
    await session.commit()
    boxes = _source(await _overview(session, "machine"), "boxes")
    assert boxes["local"]["list_usd"] == pytest.approx(0.1 + 0.09)  # model-b untouched


async def test_a_week_lends_its_ratio_on_a_tie_the_earlier(session):
    host = await _boxes(session, first_seen=NOW - timedelta(days=30))
    _price(session, LOCAL_MODEL, inp=1.0, cache_read=0.1)
    _box_hour(session, host, NOW - timedelta(days=15), prompt=1_000_000, cached=500_000)  # week 7.12.
    _box_hour(session, host, NOW - timedelta(days=8), prompt=1_000_000, cached=0)         # week 14.12.
    _box_hour(session, host, NOW - timedelta(hours=2), prompt=1_000_000, cached=900_000)  # week 21.12.
    await session.commit()
    week = (await _overview(session, "machine"))["weeks"][-2]
    assert week["local"]["list_usd"] == pytest.approx(0.5 + 0.05)


async def test_a_ratio_comes_only_from_the_same_box(session):
    host = await _boxes(session, first_seen=NOW - timedelta(days=30))
    other = await _other(session)
    session.add(RuntimeTokenCounter(host_id=other, engine="vllm", first_seen_at=NOW - timedelta(days=30),
                                    updated_at=NOW))
    _price(session, LOCAL_MODEL, inp=1.0, cache_read=0.1)
    _box_hour(session, other, NOW - timedelta(hours=3), prompt=1_000_000, cached=900_000)
    _box_hour(session, host, NOW - timedelta(hours=2), prompt=1_000_000, cached=0, generated=1)
    await session.commit()
    ov = await _overview(session, "machine")
    assert _source(ov, "boxes")["estimate"]["unpriced_tokens"] == 1_000_001


async def test_a_prefixed_model_name_finds_its_price(session):
    host = await _boxes(session, first_seen=NOW - timedelta(days=30))
    _price(session, LOCAL_MODEL, out=1.0)
    _box_hour(session, host, NOW - timedelta(hours=2), model="vendor/" + LOCAL_MODEL, generated=1_000_000)
    await session.commit()
    assert _source(await _overview(session, "machine"), "boxes")["local"]["list_usd"] == pytest.approx(1.0)


async def test_a_windows_path_model_name_finds_its_price(session):
    host = await _boxes(session, first_seen=NOW - timedelta(days=30))
    _price(session, LOCAL_MODEL, out=1.0)
    _box_hour(session, host, NOW - timedelta(hours=2), model="C:\\models\\" + LOCAL_MODEL, generated=1_000_000)
    await session.commit()
    assert _source(await _overview(session, "machine"), "boxes")["local"]["list_usd"] == pytest.approx(1.0)


@pytest.mark.parametrize("host_enabled, runtime_enabled, readable", [
    (True, True, True), (True, False, False), (False, True, False), (False, False, False)])
async def test_boxes_reader_requires_an_enabled_host_and_slot_runtime(session, host_enabled, runtime_enabled, readable):
    host = Host(slug="box-read", display_name="Box read", kind="agent", enabled=host_enabled)
    session.add(host)
    await session.flush()
    session.add(Runtime(slug="rt-a", display_name="A", runtime_type="openai_compatible",
                        endpoint="http://box-a.invalid:8000/v1", model_identifier=LOCAL_MODEL,
                        host_id=host.id, enabled=runtime_enabled, is_slot=True))
    await session.commit()
    readers = await usage_scope.readers(session)
    assert next(r for r in readers if r["id"] == "boxes")["readable"] is readable


# Around midnight and a week change in Berlin, on the autumn clock change
# (Sunday 2026-10-25, 03:00 CEST -> 02:00 CET) and the spring one (2026-03-29).
_NOWS = [
    datetime(2026, 10, 25, 22, 50, tzinfo=UTC),   # Sunday 23:50 CET, last minutes of the week
    datetime(2026, 10, 25, 23, 10, tzinfo=UTC),   # Monday 00:10 CET, new week
    datetime(2026, 3, 29, 21, 59, tzinfo=UTC),    # Sunday 23:59 CEST after the spring change
    datetime(2026, 12, 22, 10, 0, tzinfo=UTC),
]


@pytest.mark.parametrize("now", _NOWS)
@pytest.mark.parametrize("seed", [1, 2, 3])
async def test_sources_days_and_models_add_up(session, now, seed):
    rnd = random.Random(seed)
    host = await _boxes(session, first_seen=now - timedelta(days=20))
    boxes = {LOCAL_MODEL: host, LOCAL_ELSEWHERE: await _other(session)}
    for _ in range(400):
        # a few rows lie in the future: in no day and no week
        ts = now - timedelta(minutes=rnd.randint(-120, 60 * 24 * 12))
        model = rnd.choice([CLOUD_MODEL, "unpriced-model", LOCAL_MODEL, LOCAL_ELSEWHERE, "Org/Box-Model-A"])
        cost = None if model == "unpriced-model" or rnd.random() < 0.1 else round(rnd.random(), 3)
        locality = rnd.choice([None, None, "local", "cloud"])
        box = boxes.get(model) if locality != "cloud" and rnd.random() < 0.8 else None
        session.add(_row(ts, origin=rnd.choice(["chat", "terminal", "service", "chat"]),
                         model=model, out=rnd.randint(0, 900), inp=rnd.randint(0, 50), cost=cost,
                         locality=locality, box=box))
    seen = set()
    for _ in range(120):
        at = (now - timedelta(hours=rnd.randint(0, 24 * 12))).replace(minute=0, second=0, microsecond=0)
        if at not in seen:
            seen.add(at)
            _hour(session, host, at, generated=rnd.randint(0, 3000))
    await session.commit()

    today = now.astimezone(ZoneInfo(ZRH)).date()
    monday = today - timedelta(days=today.weekday())
    for scope in ("argyelan", "machine"):
        ov = await _overview(session, scope, now=now, tz=ZRH, days=30, weeks=3)
        assert ov["days"][-1]["date"] == today.isoformat()
        _check_invariant(ov, monday)


# ── when each source last answered ────────────────────────────────────────


# The live rhythm (measured 28.12.): one harvest pass every 451-464 s.
PASS = 455.0
HOURS_8 = 8 * 3600.0


def _read(reader, at, *gaps, armed=None):
    g = list(gaps) + [None] * (3 - len(gaps))
    return UsageRead(reader=reader, measured_at=at, gap_s=g[0], prev_gap_s=g[1], prev2_gap_s=g[2],
                     armed_at=armed)


async def test_measured_at_and_stale_follow_the_real_rhythm(session):
    session.add(_read("chats", NOW - timedelta(seconds=3 * PASS - 30), PASS, PASS - 4, PASS + 3))
    session.add(_read("terminal", NOW - timedelta(seconds=3 * PASS + 30)))
    await _boxes(session, first_seen=NOW - timedelta(days=3), read_at=NOW - timedelta(minutes=4))
    ov = await _overview(session, "machine")
    chats, terminal = _source(ov, "chats"), _source(ov, "terminal")
    assert chats["measured_at"] == (NOW - timedelta(seconds=3 * PASS - 30)).isoformat()
    assert chats["stale"] is False  # two and a half passes late: not yet
    assert terminal["stale"] is True  # three of the chats' passes missed


@pytest.mark.parametrize("gaps", [
    (HOURS_8, PASS, PASS),          # dies after the first pass that followed an 8 h pause
    (PASS, HOURS_8, PASS),          # ... after the second
    (5.0, PASS, PASS),              # one quick extra pass does not shorten it either
])
async def test_one_odd_interval_does_not_move_the_rhythm(session, gaps):
    session.add(_read("chats", NOW - timedelta(seconds=3 * PASS + 60), *gaps))
    assert _source(await _overview(session), "chats")["stale"] is True
    row = await session.get(UsageRead, "chats")
    row.measured_at = NOW - timedelta(seconds=2 * PASS)
    await session.commit()
    assert _source(await _overview(session), "chats")["stale"] is False


async def test_the_terminal_is_judged_by_the_chats_rhythm(session):
    """Switch off 5 days, on again, one pass, then the terminal breaks: its own
    last interval is 5 days, the chats still pass every 455 s."""
    session.add(_read("chats", NOW, PASS, PASS, PASS))
    session.add(_read("terminal", NOW - timedelta(seconds=3 * PASS + 60), 5 * 86400.0, PASS, PASS,
                      armed=NOW - timedelta(seconds=PASS * 4)))
    assert _source(await _overview(session, "machine"), "terminal")["stale"] is True


async def test_without_a_known_rhythm_nothing_is_stale(session):
    session.add(UsageRead(reader="chats", measured_at=NOW - timedelta(days=2)))
    ov = await _overview(session, "machine")
    assert _source(ov, "chats")["stale"] is False
    assert _source(ov, "terminal")["stale"] is False and _source(ov, "terminal")["measured_at"] is None
    assert _source(ov, "boxes")["stale"] is False  # no box to read


async def test_a_source_just_switched_on_is_not_stale_before_its_first_due_pass(session):
    session.add(_read("chats", NOW, PASS, PASS, PASS))
    session.add(_read("terminal", NOW - timedelta(days=3), armed=NOW - timedelta(seconds=PASS)))
    await session.commit()
    assert _source(await _overview(session, "machine"), "terminal")["stale"] is False
    row = await session.get(UsageRead, "terminal")
    row.armed_at = NOW - timedelta(seconds=3 * PASS + 1)
    await session.commit()
    assert _source(await _overview(session, "machine"), "terminal")["stale"] is True


async def test_turning_the_switch_on_arms_the_terminal(session):
    await usage_scope.set_machine(session, True)
    first = (await session.get(UsageRead, "terminal")).armed_at
    assert first is not None
    await usage_scope.set_machine(session, True)  # already on: no new start
    assert (await session.get(UsageRead, "terminal")).armed_at == first


async def test_each_reading_keeps_the_last_three_intervals(session):
    at = NOW - timedelta(seconds=4 * PASS)
    for k in range(4):
        await usage_scope.mark_read(session, "chats", at + timedelta(seconds=k * PASS + k * k))
    row = await session.get(UsageRead, "chats")
    assert (row.gap_s, row.prev_gap_s, row.prev2_gap_s) == (PASS + 5, PASS + 3, PASS + 1)


async def _counter(session):
    from sqlmodel import select

    return (await session.exec(select(RuntimeTokenCounter))).one()


async def test_a_box_not_read_for_three_of_its_rounds_is_stale(session):
    await _boxes(session, first_seen=NOW - timedelta(days=3), read_at=NOW - timedelta(minutes=16))
    counter = await _counter(session)
    counter.gap_s, counter.prev_gap_s, counter.prev2_gap_s = 300.0, 310.0, 305.0
    await session.commit()
    assert _source(await _overview(session, "machine"), "boxes")["stale"] is True
    counter.gap_s = counter.prev_gap_s = counter.prev2_gap_s = 400.0  # slower: 16 min is not three
    await session.commit()
    assert _source(await _overview(session, "machine"), "boxes")["stale"] is False


async def test_a_box_rhythm_is_never_below_the_flush_interval(session, monkeypatch):
    """Backend start 10 s before the full hour: the ledger books at start and
    again at the hour, a 10 s interval. 4 min later the box is not stale."""
    from app.config import settings

    monkeypatch.setattr(settings, "runtime_token_flush_interval", 300)
    await _boxes(session, first_seen=NOW - timedelta(days=3), read_at=NOW - timedelta(minutes=4))
    counter = await _counter(session)
    counter.gap_s, counter.prev_gap_s, counter.prev2_gap_s = 10.0, 10.0, None
    await session.commit()
    assert _source(await _overview(session, "machine"), "boxes")["stale"] is False
    counter.updated_at = NOW - timedelta(seconds=3 * 300 + 30)
    await session.commit()
    assert _source(await _overview(session, "machine"), "boxes")["stale"] is True


async def test_the_oldest_box_decides(session):
    host = await _boxes(session, first_seen=NOW - timedelta(days=3), read_at=NOW - timedelta(minutes=30))
    other = await _other(session)
    session.add(RuntimeTokenCounter(host_id=other, engine="vllm", first_seen_at=NOW - timedelta(days=3),
                                    updated_at=NOW - timedelta(minutes=1), gap_s=300.0, prev_gap_s=300.0))
    old = await _counter_of(session, host)
    old.gap_s = old.prev_gap_s = 300.0
    await session.commit()
    boxes = _source(await _overview(session, "machine"), "boxes")
    assert boxes["stale"] is True
    assert boxes["measured_at"] == (NOW - timedelta(minutes=30)).isoformat()


async def _counter_of(session, host):
    from sqlmodel import select

    return (await session.exec(select(RuntimeTokenCounter).where(RuntimeTokenCounter.host_id == host))).one()


async def test_the_ledger_keeps_its_last_three_intervals(session):
    from app.services.runtime_token_ledger import book_counters

    host = uuid.uuid4()
    t0 = NOW - timedelta(hours=1)
    for k, sec in enumerate((0, 300, 610, 900)):
        await book_counters(session, host_id=host, engine="vllm",
                            counters={"prompt": 10.0 * k, "cached": 0.0, "generated": 5.0 * k},
                            at=t0 + timedelta(seconds=sec))
    c = await _counter(session)
    assert (c.gap_s, c.prev_gap_s, c.prev2_gap_s) == (290.0, 310.0, 300.0)


@pytest.mark.parametrize("off", ["host", "runtime"])
async def test_a_box_switched_off_on_purpose_is_not_stale(session, off):
    await _boxes(session, first_seen=NOW - timedelta(days=3), read_at=NOW - timedelta(days=1),
                 host_enabled=off != "host", runtime_enabled=off != "runtime")
    counter = (await session.exec(__import__("sqlmodel").select(RuntimeTokenCounter))).one()
    counter.gap_s = counter.prev_gap_s = 300.0
    await session.commit()
    boxes = _source(await _overview(session, "machine"), "boxes")
    assert boxes["stale"] is False
    assert boxes["measured_at"] == (NOW - timedelta(days=1)).isoformat()


async def test_a_missing_agent_folder_is_no_reading(session, tmp_path):
    from app.services.token_harvester import run_harvest

    await run_harvest(session, machine=False, agent_base_paths=[str(tmp_path / "nowhere")],
                      boss_base_paths=[], grok_log_path=str(tmp_path / "g"), hermes_state_db_path=str(tmp_path / "h"),
                      heads_root=str(tmp_path / "heads"), agent_slug_map={}, task_workspace_map={})
    assert await session.get(UsageRead, "chats") is None


async def test_a_pass_with_nothing_new_still_moves_measured_at(session, tmp_path):
    from app.services.token_harvester import run_harvest

    (tmp_path / "agents").mkdir()
    empty = dict(agent_base_paths=[str(tmp_path / "agents")], boss_base_paths=[str(tmp_path / "none")],
                 grok_log_path=str(tmp_path / "g.jsonl"), hermes_state_db_path=str(tmp_path / "h.db"),
                 heads_root=str(tmp_path / "heads"), agent_slug_map={}, task_workspace_map={})
    (tmp_path / "outside").mkdir()
    outside = {**empty, "boss_base_paths": [str(tmp_path / "outside")]}
    await run_harvest(session, machine=False, **outside)
    first = await session.get(UsageRead, "chats")
    assert first is not None
    assert await session.get(UsageRead, "terminal") is None  # behind the switch: not read

    # On, but nothing outside can be read (no folder mounted): no answer.
    await run_harvest(session, machine=True, **empty)
    assert await session.get(UsageRead, "terminal") is None

    await run_harvest(session, machine=True, **outside)
    session.expire_all()
    assert await session.get(UsageRead, "terminal") is not None
    assert (await session.get(UsageRead, "chats")).measured_at >= first.measured_at


# ── services and paid money ───────────────────────────────────────────────


async def test_paid_money_stays_apart_from_the_list_price(session, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "voice_live_enabled", True)
    session.add(VoiceLiveCall(ref_hash="r1", model="realtime", started_at=NOW - timedelta(hours=2),
                              last_seen_at=NOW - timedelta(hours=1), duration_s=60, cost_usd=0.42,
                              output_audio_tokens=900))
    session.add(VoiceLiveCall(ref_hash="r0", model="realtime", started_at=NOW - timedelta(days=3),
                              last_seen_at=NOW - timedelta(days=3), duration_s=60, cost_usd=9.0))
    session.add(_row(NOW - timedelta(hours=1), cost=1.0, out=5))
    await session.commit()
    ov = await _overview(session, admin=True)
    assert ov["paid_week_usd"] == pytest.approx(0.42)
    voice = next(s for s in ov["services"] if s["id"] == "voice")
    assert voice["measured"] is True and voice["paid_usd"] == pytest.approx(0.42)
    assert voice["tokens"] is None and voice["list_usd"] is None
    assert ov["days"][-1]["cloud"]["list_usd"] == 1.0
    assert ov["weeks"][-1]["cloud"]["list_usd"] == 1.0


async def test_no_voice_set_up_means_paid_unknown(session, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "voice_live_enabled", False)
    ov = await _overview(session, admin=True)
    assert ov["paid_week_usd"] is None
    assert all(s["id"] != "voice" for s in ov["services"])


async def test_a_service_nobody_can_measure_says_so(session, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "ai_insights_provider", "ollama_cloud")
    ov = await _overview(session, admin=True)
    cloud = next(s for s in ov["services"] if s["id"] == "ollama_cloud")
    assert cloud == {"id": "ollama_cloud", "name": "Ollama Cloud", "measured": False,
                     "measured_at": None, "tokens": None, "list_usd": None, "paid_usd": None}


async def test_dictation_with_a_cloud_key_is_listed_as_not_measured(session):
    from app.models.secret import Secret

    assert all(s["id"] != "dictation" for s in (await _overview(session, admin=True))["services"])
    session.add(Secret(key="elevenlabs_api_key", encrypted_value="not-a-real-value"))
    await session.commit()
    dictation = next(s for s in (await _overview(session, admin=True))["services"] if s["id"] == "dictation")
    assert dictation["measured"] is False and dictation["tokens"] is None


async def test_service_rows_are_listed_under_services(session):
    session.add(_row(NOW - timedelta(hours=1), origin="service", out=12, cost=0.25))
    await session.commit()
    ov = await _overview(session)
    bench = next(s for s in ov["services"] if s["id"] == "bench")
    assert bench["measured"] is True and bench["tokens"] == 12 and bench["list_usd"] == 0.25
    assert bench["paid_usd"] is None
    assert _source(ov, "services")["cloud"]["tokens"] == 12
    assert _source(ov, "chats")["cloud"]["tokens"] == 0


# ── complete_since ────────────────────────────────────────────────────────


async def test_complete_since_follows_what_was_read(session):
    session.add(_row(datetime(2026, 11, 3, 14, 0, tzinfo=UTC), origin="terminal"))
    await session.commit()
    assert (await _overview(session, "argyelan"))["complete_since"] is None
    assert (await _overview(session, "machine"))["complete_since"] == "2026-11-04"

    await _boxes(session, first_seen=datetime(2026, 11, 20, 8, 41, tzinfo=UTC))
    assert (await _overview(session, "machine"))["complete_since"] == "2026-11-21"


async def test_complete_since_on_midnight_is_that_day(session):
    session.add(_row(datetime(2026, 11, 2, 23, 0, tzinfo=UTC), origin="terminal"))
    await session.commit()
    assert (await _overview(session, "machine", tz=ZRH))["complete_since"] == "2026-11-03"


async def test_complete_since_is_null_when_nothing_outside_was_read(session):
    session.add(_row(NOW - timedelta(days=2)))
    await session.commit()
    assert (await _overview(session, "machine"))["complete_since"] is None


# ── what the answer never carries ─────────────────────────────────────────


async def test_the_answer_names_no_title_folder_session_or_file(session):
    session.add_all([
        _row(NOW - timedelta(hours=1), origin="terminal", source_file=f"/home/{MARKER}/a.jsonl",
             session_id=f"{MARKER}-session", harness=f"{MARKER}-harness"),
        _row(NOW - timedelta(hours=1), origin="chat", source_file=f"/agents/{MARKER}/b.jsonl",
             session_id=f"{MARKER}-chat"),
    ])
    await session.commit()
    for scope in ("argyelan", "machine"):
        text = json.dumps(await _overview(session, scope))
        assert MARKER not in text
        for word in ("source_file", "session_id", "title", "folder", "path"):
            assert word not in text


# ── the endpoint ──────────────────────────────────────────────────────────


async def _login_as(client, role: str) -> None:
    from sqlmodel.ext.asyncio.session import AsyncSession

    from app.auth import create_access_token
    from app.models.user import User
    from tests.conftest import test_engine

    uid = uuid.uuid4()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(User(id=uid, email=f"{role}-{uid.hex[:6]}@mc.local", name=role, role=role, is_active=True))
        await s.commit()
    client.headers["Authorization"] = f"Bearer {create_access_token(str(uid), role)}"


async def _switch(on: bool) -> None:
    from sqlmodel.ext.asyncio.session import AsyncSession

    from tests.conftest import test_engine

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        await usage_scope.set_machine(s, on)
        await s.commit()


async def _seed_terminal() -> None:
    from sqlmodel.ext.asyncio.session import AsyncSession

    from tests.conftest import test_engine

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(_row(datetime.now(UTC) - timedelta(minutes=5), origin="terminal", out=999))
        await s.commit()


@pytest.mark.parametrize("role", ["viewer", "operator"])
async def test_only_an_admin_sees_the_machine(client, role):
    await _switch(True)
    await _seed_terminal()
    await _login_as(client, role)
    ov = (await client.get("/api/v1/intelligence/overview?days=7&weeks=2&tz=UTC")).json()
    assert ov["scope"] == "argyelan"
    assert {s["id"] for s in ov["sources"]} <= {"chats", "services"}
    assert ov["complete_since"] is None
    assert sum(d["cloud"]["tokens"] for d in ov["days"]) == 0


async def test_an_admin_sees_the_machine_only_while_the_switch_is_on(client):
    await _seed_terminal()
    await _login_as(client, "admin")
    url = "/api/v1/intelligence/overview?days=7&weeks=2&tz=UTC"
    assert (await client.get(url)).json()["scope"] == "argyelan"
    await _switch(True)
    ov = (await client.get(url)).json()
    assert ov["scope"] == "machine"
    assert sum(d["cloud"]["tokens"] for d in ov["days"]) == 999
    await _switch(False)
    assert (await client.get(url)).json()["scope"] == "argyelan"


async def test_the_endpoint_answers_the_whole_shape(auth_client):
    resp = await auth_client.get("/api/v1/intelligence/overview?days=371&weeks=12&tz=Europe/Berlin")
    assert resp.status_code == 200
    ov = resp.json()
    assert set(ov) == {"generated_at", "tz", "scope", "complete_since", "paid_week_usd", "box_models_known_since", "days",
                       "weeks", "sources", "services", "models", "period"}
    assert ov["period"] is None
    assert len(ov["days"]) == 371 and len(ov["weeks"]) == 12
    assert set(ov["days"][0]) == {"date", "cloud", "local"}
    assert set(ov["weeks"][0]) == {"week", "week_start", "cloud", "local"}
    for s in ov["sources"]:
        assert set(s) == {"id", "cloud", "local", "measured_at", "stale"}


async def test_an_unknown_zone_counts_in_the_servers_and_a_login_is_needed(client, auth_client, monkeypatch):
    """A browser can name a zone nobody knows ("Etc/Unknown"): the answer then
    counts in the server's own zone and names it, the page is never dead."""
    from app.config import settings

    monkeypatch.setattr(settings, "usage_timezone", "America/New_York")
    for path in ("intelligence/overview", "system/daily-metrics"):
        for unknown in ("Etc/Unknown", "Mars/Olympus", "../x"):
            assert (await auth_client.get(f"/api/v1/{path}", params={"tz": unknown})).status_code == 200
    ov = (await auth_client.get("/api/v1/intelligence/overview?tz=Etc/Unknown")).json()
    assert ov["tz"] == "America/New_York"
    client.headers.pop("Authorization", None)
    assert (await client.get("/api/v1/intelligence/overview")).status_code in (401, 403)


async def test_no_other_usage_answer_is_open_to_a_member(client):
    """The page's answer is the only one under /intelligence a member may read
    (its numbers follow the account); everything else there is for admins."""
    from app.main import app

    await _login_as(client, "viewer")
    routes = {(m, r.path) for r in app.routes if getattr(r, "path", "").startswith("/api/v1/intelligence/")
              for m in r.methods if m != "HEAD"}
    open_to_a_member = {(m, p) for m, p in routes if (await client.request(m, p)).status_code != 403}
    assert open_to_a_member == {("GET", "/api/v1/intelligence/overview")}


@pytest.mark.parametrize("role", ["viewer", "operator", "admin"])
@pytest.mark.parametrize("on", [True, False])
async def test_home_and_insights_show_the_same_week_to_every_account(client, role, on):
    """The card on Home reads the overview's own week, in the scope the
    account may see: no other sum, and never the operator's terminal."""
    from sqlmodel.ext.asyncio.session import AsyncSession

    from tests.conftest import test_engine

    now = datetime.now(UTC)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add_all([_row(now - timedelta(seconds=5), origin="terminal", out=987_654, cost=4321.5),
                   _row(now - timedelta(seconds=5), origin="chat", out=1_000, cost=0.5),
                   _row(now - timedelta(seconds=5), origin="chat", out=3_000, cost=None, locality="local")])
        await s.commit()
    await _switch(on)
    await _login_as(client, role)
    zone = "tz=America/New_York"
    resp = await client.get(f"/api/v1/system/daily-metrics?{zone}")
    week = resp.json()["usage_week"]
    ov = (await client.get(f"/api/v1/intelligence/overview?{zone}")).json()["weeks"][-1]
    assert week == {
        "week": ov["week"],
        "tokens": ov["cloud"]["tokens"] + ov["local"]["tokens"],
        "list_usd": _add_known(ov["cloud"]["list_usd"], ov["local"]["list_usd"]),
        "local_share": ov["local"]["tokens"] / (ov["cloud"]["tokens"] + ov["local"]["tokens"]),
    }
    assert week["tokens"] == (991_654 if role == "admin" and on else 4_000)
    if not (role == "admin" and on):
        assert "4321" not in resp.text and "987654" not in resp.text


async def _seed_money() -> None:
    from sqlmodel.ext.asyncio.session import AsyncSession

    from app.models.secret import Secret
    from tests.conftest import test_engine

    now = datetime.now(UTC)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(VoiceLiveCall(ref_hash=uuid.uuid4().hex, model="realtime", started_at=now - timedelta(minutes=3),
                            last_seen_at=now - timedelta(minutes=1), duration_s=60, cost_usd=12.34))
        s.add(Secret(key="elevenlabs_api_key", encrypted_value="not-a-real-value"))
        await s.commit()


@pytest.mark.parametrize("role", ["viewer", "operator", "admin"])
async def test_money_and_the_services_set_up_only_for_an_admin(client, role, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "voice_live_enabled", True)
    monkeypatch.setattr(settings, "ai_insights_provider", "ollama_cloud")
    await _seed_money()
    await _login_as(client, role)
    ov = (await client.get("/api/v1/intelligence/overview?days=7&weeks=2&tz=UTC")).json()
    ids = {s["id"] for s in ov["services"]}
    if role == "admin":
        assert ov["paid_week_usd"] == pytest.approx(12.34)
        assert {"voice", "dictation", "ollama_cloud"} <= ids
    else:
        assert ov["paid_week_usd"] is None
        assert not ids & {"voice", "dictation", "ollama_cloud"}
        assert "12.34" not in json.dumps(ov)


# ── an optional source that a person ended ────────────────────────────────


async def test_an_ended_source_keeps_its_numbers_and_stops_warning(session):
    ended = NOW - timedelta(minutes=1)
    session.add(_read("chats", NOW, PASS, PASS, PASS))
    session.add(_read("terminal", NOW - timedelta(days=3), PASS, PASS, PASS))
    session.add(_row(NOW - timedelta(days=1), origin="terminal"))
    await session.commit()
    await usage_scope.set_source_ended(session, "terminal", True, at=ended)

    terminal = _source(await _overview(session, "machine"), "terminal")
    assert terminal["stale"] is False
    assert terminal["ended_at"] == ended.isoformat()
    assert terminal["cloud"]["tokens"] == 10


async def _ended_terminal(session) -> datetime:
    ended = NOW - timedelta(days=2)
    session.add(_read("chats", NOW, PASS, PASS, PASS))
    await session.commit()
    await usage_scope.set_source_ended(session, "terminal", True, at=ended)
    return ended


async def test_an_ended_terminal_counts_again_only_on_new_data_after_the_end(session):
    ended = await _ended_terminal(session)

    # A pass that finds nothing moves measured_at, but is not new data.
    await usage_scope.mark_read(session, "terminal", NOW)
    assert _source(await _overview(session, "machine"), "terminal")["ended_at"] == ended.isoformat()

    # An old row read late is still not after the end.
    session.add(_row(ended - timedelta(hours=1), origin="terminal"))
    await session.commit()
    assert _source(await _overview(session, "machine"), "terminal")["ended_at"] == ended.isoformat()

    # A new row after the end opens the source again; a later quiet pass warns.
    session.add(_row(ended + timedelta(hours=1), origin="terminal"))
    await session.commit()
    terminal = _source(await _overview(session, "machine"), "terminal")
    assert "ended_at" not in terminal
    row = await session.get(UsageRead, "terminal")
    row.measured_at = NOW - timedelta(seconds=3 * PASS + 60)
    row.gap_s, row.prev_gap_s, row.prev2_gap_s = PASS, PASS, PASS
    await session.commit()
    assert _source(await _overview(session, "machine"), "terminal")["stale"] is True


async def test_ended_terminal_ignores_a_chat_answer_after_the_end(session):
    ended = await _ended_terminal(session)
    session.add(_row(ended + timedelta(hours=1), origin="chat"))
    await session.commit()
    assert _source(await _overview(session, "machine"), "terminal")["ended_at"] == ended.isoformat()


async def test_ended_terminal_ignores_a_future_event(session):
    ended = await _ended_terminal(session)
    session.add(_row(NOW + timedelta(hours=1), origin="terminal"))
    await session.commit()
    assert _source(await _overview(session, "machine"), "terminal")["ended_at"] == ended.isoformat()


async def test_ended_terminal_ignores_an_event_at_the_end_exactly(session):
    ended = await _ended_terminal(session)
    session.add(_row(ended, origin="terminal"))
    await session.commit()
    assert _source(await _overview(session, "machine"), "terminal")["ended_at"] == ended.isoformat()


async def test_resuming_clears_the_end_for_the_overview(session):
    await _ended_terminal(session)
    assert _source(await _overview(session, "machine"), "terminal")["ended_at"] is not None
    await usage_scope.set_source_ended(session, "terminal", False)
    assert "ended_at" not in _source(await _overview(session, "machine"), "terminal")


async def test_only_terminal_can_be_ended(auth_client):
    resp = await auth_client.put("/api/v1/intelligence/usage-sources/terminal/ended", json={"ended": True})
    assert resp.status_code == 200, resp.text
    assert resp.json()["ended"] is True
    resp = await auth_client.put("/api/v1/intelligence/usage-sources/terminal/ended", json={"ended": False})
    assert resp.status_code == 200, resp.text
    assert resp.json()["ended"] is False
    for source in ("chats", "boxes", "services", "nope"):
        resp = await auth_client.put(f"/api/v1/intelligence/usage-sources/{source}/ended", json={"ended": True})
        assert resp.status_code == 422, resp.text
