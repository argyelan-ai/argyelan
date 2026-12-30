"""The Insights overview for an asked period (``from``/``to``).

A period speaks of its own days for sources, models, services and paid money;
the days/weeks grid and everything that speaks of now stay untouched. The
numbers add up for every period, seven single days add up to their week and a
box day never depends on which period was asked.
"""
from __future__ import annotations

import json
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.models.voice_live_call import VoiceLiveCall
from app.services import usage_overview
from tests.test_usage_overview import (
    CLOUD_MODEL,
    LOCAL_MODEL,
    NOW,
    UTC,
    _add_known,
    _box_hour,
    _boxes,
    _login_as,
    _price,
    _row,
    _source,
    _switch,
)

ZRH = "Europe/Berlin"
BEFORE_PERIOD = Path(__file__).resolve().parent / "fixtures" / "insights_before_period.json"


async def _period_overview(session, scope: str = "argyelan", *, date_from: date, date_to: date, **kw) -> dict:
    kw.setdefault("now", NOW)
    kw.setdefault("tz", "UTC")
    return await usage_overview.compute_overview(
        session, scope=scope, date_from=date_from, date_to=date_to, **kw)


async def _seed(session) -> uuid.UUID:
    box = await _boxes(session, first_seen=datetime(2026, 3, 1, tzinfo=UTC))
    _price(session, LOCAL_MODEL, inp=1.0, out=2.0, cache_read=0.1, since=datetime(2026, 1, 1, tzinfo=UTC))
    _price(session, LOCAL_MODEL, inp=3.0, out=6.0, cache_read=0.3, since=datetime(2026, 11, 2, tzinfo=UTC))

    # Around the spring clock change (Europe/Berlin: 2026-03-29).
    session.add(_row(datetime(2026, 3, 28, 22, 15, tzinfo=UTC), origin="chat", out=111, cost=0.5))
    session.add(_row(datetime(2026, 3, 29, 10, 0, tzinfo=UTC), origin="service", out=22, cost=0.2))
    session.add(_row(datetime(2026, 3, 29, 12, 0, tzinfo=UTC), origin="terminal", out=33, cost=0.3))
    session.add(_row(datetime(2026, 3, 30, 1, 0, tzinfo=UTC), origin="chat", out=44, cost=0.4))
    _box_hour(session, box, datetime(2026, 3, 28, 22, tzinfo=UTC), prompt=100_000, cached=50_000, generated=1_000)
    _box_hour(session, box, datetime(2026, 3, 29, 0, tzinfo=UTC), prompt=100_000, cached=50_000, generated=1_000)
    _box_hour(session, box, datetime(2026, 3, 29, 1, tzinfo=UTC), prompt=100_000, cached=50_000, generated=1_000)

    # Around the autumn clock change (Europe/Berlin: 2026-10-25).
    session.add(_row(datetime(2026, 10, 24, 22, 30, tzinfo=UTC), origin="chat", out=55, cost=0.6))
    session.add(_row(datetime(2026, 10, 25, 0, 30, tzinfo=UTC), origin="terminal", out=65, cost=0.7))
    session.add(_row(datetime(2026, 10, 25, 23, 30, tzinfo=UTC), origin="service", out=75, cost=0.8))
    _box_hour(session, box, datetime(2026, 10, 24, 22, tzinfo=UTC), prompt=100_000, cached=50_000, generated=1_000)
    _box_hour(session, box, datetime(2026, 10, 25, 1, tzinfo=UTC), prompt=100_000, cached=50_000, generated=1_000)

    # Over a price change (the new LOCAL_MODEL price starts 2026-11-02).
    for day in (1, 2, 3):
        session.add(_row(datetime(2026, 11, day, 9, 0, tzinfo=UTC), origin="chat", out=10 * day, cost=0.1 * day))
        _box_hour(session, box, datetime(2026, 11, day, 12, tzinfo=UTC),
                  prompt=1_000_000, cached=500_000, generated=10_000)

    # Empty day: 2026-12-05 (no row, no box hour).
    # Day with only box usage.
    _box_hour(session, box, datetime(2026, 12, 10, 12, tzinfo=UTC),
              prompt=2_000_000, cached=1_000_000, generated=5_000)
    # Day with a model that has no price.
    session.add(_row(datetime(2026, 12, 11, 9, 0, tzinfo=UTC), model="unpriced-model", cost=None, out=7))

    # A whole past week (2026-12-14 .. 2026-12-20) with a cache ratio, an
    # hour edge over midnight and rows from every origin.
    session.add(_row(datetime(2026, 12, 14, 9, 0, tzinfo=UTC), origin="chat", out=100, cost=0.1))
    session.add(_row(datetime(2026, 12, 15, 10, 0, tzinfo=UTC), origin="chat", model=LOCAL_MODEL,
                     out=200, inp=100, cost=0.05, locality="local", box=box))
    session.add(_row(datetime(2026, 12, 16, 0, 5, tzinfo=UTC), origin="chat", model=LOCAL_MODEL,
                     out=4_000, inp=1_000, cost=0.2, locality="local", box=box))
    session.add(_row(datetime(2026, 12, 17, 12, 0, tzinfo=UTC), origin="service", out=50, cost=0.07))
    session.add(_row(datetime(2026, 12, 18, 13, 0, tzinfo=UTC), origin="terminal", out=60, cost=0.08))
    session.add(_row(datetime(2026, 12, 19, 14, 0, tzinfo=UTC), origin="chat", model="unpriced-model",
                     out=70, cost=None))
    session.add(_row(datetime(2026, 12, 20, 15, 0, tzinfo=UTC), origin="chat", out=80, cost=0.09))
    _box_hour(session, box, datetime(2026, 12, 14, 1, tzinfo=UTC),
              prompt=1_000_000, cached=400_000, generated=1_000)
    _box_hour(session, box, datetime(2026, 12, 15, 23, tzinfo=UTC), prompt=0, cached=0, generated=10_000)
    _box_hour(session, box, datetime(2026, 12, 16, 2, tzinfo=UTC),
              prompt=1_000_000, cached=0, generated=2_000)
    _box_hour(session, box, datetime(2026, 12, 18, 3, tzinfo=UTC),
              prompt=500_000, cached=100_000, generated=500)

    # The running week up to today (2026-12-21 .. 2026-12-22).
    session.add(_row(datetime(2026, 12, 21, 10, 0, tzinfo=UTC), origin="chat", out=90, cost=0.11))
    session.add(_row(datetime(2026, 12, 21, 11, 0, tzinfo=UTC), origin="terminal", out=30, cost=0.03))
    session.add(_row(datetime(2026, 12, 22, 8, 0, tzinfo=UTC), origin="service", out=20, cost=0.02))
    _box_hour(session, box, datetime(2026, 12, 21, 5, tzinfo=UTC),
              prompt=200_000, cached=50_000, generated=1_000)

    await session.commit()
    return box


def _check_invariant(ov: dict, date_from: date, date_to: date) -> None:
    assert ov["period"] == {"from": date_from.isoformat(), "to": date_to.isoformat()}
    days = [d for d in ov["days"] if date_from <= date.fromisoformat(d["date"]) <= date_to]
    for side in ("cloud", "local"):
        by_days = sum(d[side]["tokens"] for d in days)
        by_sources = sum(s[side]["tokens"] for s in ov["sources"])
        by_models = sum(m["tokens"] for m in ov["models"] if m["where"] == side)
        assert by_days == by_sources == by_models, (side, by_days, by_sources, by_models)

        usd_days = usd_sources = usd_models = None
        for d in days:
            usd_days = _add_known(usd_days, d[side]["list_usd"])
        for s in ov["sources"]:
            usd_sources = _add_known(usd_sources, s[side]["list_usd"])
        for m in ov["models"]:
            if m["where"] == side:
                usd_models = _add_known(usd_models, m["list_usd"])
        assert (usd_days is None) == (usd_sources is None) == (usd_models is None), side
        if usd_days is not None:
            assert usd_days == pytest.approx(usd_sources) == pytest.approx(usd_models)

    for m in ov["models"]:
        if "parts" in m:
            known = [p["list_usd"] for p in m["parts"] if p["list_usd"] is not None]
            if m["list_usd"] is None:
                assert not known
            else:
                assert sum(known) == pytest.approx(m["list_usd"], abs=1e-6)

    service_tokens = sum(s["tokens"] or 0 for s in ov["services"])
    services_source = _source(ov, "services")
    assert service_tokens == (services_source["cloud"]["tokens"] + services_source["local"]["tokens"]
                              if services_source else 0)


PERIODS = [
    (date(2026, 12, 21), date(2026, 12, 21)),  # one day
    (date(2026, 12, 14), date(2026, 12, 20)),  # one whole past week
    (date(2026, 12, 21), date(2026, 12, 22)),  # the running week up to today
    (date(2026, 3, 28), date(2026, 3, 30)),    # over the spring clock change
    (date(2026, 10, 24), date(2026, 10, 26)),  # over the autumn clock change
    (date(2026, 11, 1), date(2026, 11, 3)),    # over a price change
    (date(2026, 12, 10), date(2026, 12, 10)),  # only box usage
    (date(2026, 12, 11), date(2026, 12, 11)),  # a model without a price
    (date(2026, 12, 5), date(2026, 12, 5)),    # an empty day
]


async def test_every_period_adds_up_in_both_scopes(session):
    await _seed(session)
    for date_from, date_to in PERIODS:
        for scope in ("argyelan", "machine"):
            ov = await _period_overview(session, scope, date_from=date_from, date_to=date_to)
            _check_invariant(ov, date_from, date_to)


async def test_an_empty_period_is_empty_and_now_fields_stay(session, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "voice_live_enabled", True)
    await _seed(session)
    empty = await _period_overview(session, "machine", date_from=date(2026, 12, 5),
                                   date_to=date(2026, 12, 5), admin=True)
    current = await usage_overview.compute_overview(session, scope="machine", now=NOW, tz="UTC", admin=True)
    assert empty["models"] == []
    for source in empty["sources"]:
        assert source["cloud"] == {"tokens": 0, "list_usd": None}
        assert source["local"] == {"tokens": 0, "list_usd": None}
    assert empty["paid_week_usd"] == 0.0
    assert _source(empty, "boxes")["estimate"] is None
    for key in ("days", "weeks", "complete_since", "box_models_known_since"):
        assert empty[key] == current[key], key
    by_id = {s["id"]: s for s in empty["sources"]}
    for source in current["sources"]:
        assert by_id[source["id"]]["measured_at"] == source["measured_at"]
        assert by_id[source["id"]]["stale"] == source["stale"]


async def test_seven_single_days_add_up_to_their_week_and_box_days_are_stable(session):
    await _seed(session)
    monday, sunday = date(2026, 12, 14), date(2026, 12, 20)
    now = await usage_overview.compute_overview(session, scope="machine", now=NOW, tz="UTC")
    week = await _period_overview(session, "machine", date_from=monday, date_to=sunday)
    now_days = {d["date"]: d for d in now["days"]}
    week_days = {d["date"]: d for d in week["days"]}

    singles = []
    for offset in range(7):
        day = monday + timedelta(days=offset)
        ov = await _period_overview(session, "machine", date_from=day, date_to=day)
        singles.append(ov)
        single_day = next(d for d in ov["days"] if d["date"] == day.isoformat())
        assert single_day == week_days[day.isoformat()] == now_days[day.isoformat()]

    for sid in {s["id"] for s in week["sources"]}:
        for side in ("cloud", "local"):
            tokens = sum(_source(ov, sid)[side]["tokens"] for ov in singles)
            assert tokens == _source(week, sid)[side]["tokens"], (sid, side)
            usd = None
            for ov in singles:
                usd = _add_known(usd, _source(ov, sid)[side]["list_usd"])
            week_usd = _source(week, sid)[side]["list_usd"]
            if usd is None:
                assert week_usd is None
            else:
                assert usd == pytest.approx(week_usd)

    def models_of(ov):
        out = {}
        for m in ov["models"]:
            key = (m["model"], m["where"])
            tokens, usd = out.get(key, (0, None))
            out[key] = (tokens + m["tokens"], _add_known(usd, m["list_usd"]))
        return out

    combined: dict = {}
    for ov in singles:
        for key, (tokens, usd) in models_of(ov).items():
            total, total_usd = combined.get(key, (0, None))
            combined[key] = (total + tokens, _add_known(total_usd, usd))
    week_models = models_of(week)
    assert set(combined) == set(week_models)
    for key, (tokens, usd) in week_models.items():
        assert combined[key][0] == tokens
        if usd is None:
            assert combined[key][1] is None
        else:
            assert combined[key][1] == pytest.approx(usd)


async def test_a_period_costs_no_more_database_work_than_without(session):
    from sqlalchemy import event
    from tests.conftest import test_engine

    await _seed(session)
    statements: list[str] = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(" ".join(statement.split()).lower())

    event.listen(test_engine.sync_engine, "before_cursor_execute", capture)
    try:
        statements.clear()
        await usage_overview.compute_overview(session, scope="machine", now=NOW, tz="UTC")
        without = list(statements)
        statements.clear()
        await _period_overview(session, "machine", date_from=date(2026, 12, 14), date_to=date(2026, 12, 20))
        period = list(statements)
    finally:
        event.remove(test_engine.sync_engine, "before_cursor_execute", capture)
    assert without and len(period) == len(without)
    row_queries = lambda stmts: [s for s in stmts
                                if "from model_usage_events" in s and "group by" in s]
    assert row_queries(period) == row_queries(without)


def _voice(session, started_at: datetime, cost: float) -> None:
    session.add(VoiceLiveCall(ref_hash=uuid.uuid4().hex, model="realtime", started_at=started_at,
                              last_seen_at=started_at, duration_s=60, cost_usd=cost))


@pytest.mark.parametrize("day, included, excluded", [
    (date(2026, 10, 25),  # Europe/Berlin autumn: a 25-hour day, 02:xx repeats
     [datetime(2026, 10, 24, 22, 0, tzinfo=UTC),
      datetime(2026, 10, 25, 0, 30, tzinfo=UTC),
      datetime(2026, 10, 25, 1, 30, tzinfo=UTC),
      datetime(2026, 10, 25, 22, 59, 59, tzinfo=UTC)],
     [datetime(2026, 10, 24, 21, 59, 59, tzinfo=UTC),
      datetime(2026, 10, 25, 23, 0, tzinfo=UTC)]),
    (date(2026, 3, 29),  # Europe/Berlin spring: 02:xx does not exist
     [datetime(2026, 3, 28, 23, 0, tzinfo=UTC),
      datetime(2026, 3, 29, 0, 30, tzinfo=UTC),
      datetime(2026, 3, 29, 1, 30, tzinfo=UTC),
      datetime(2026, 3, 29, 21, 59, 59, tzinfo=UTC)],
     [datetime(2026, 3, 28, 22, 59, 59, tzinfo=UTC),
      datetime(2026, 3, 29, 22, 0, tzinfo=UTC)]),
])
async def test_paid_money_uses_local_midnights_across_clock_changes(
        session, monkeypatch, day, included, excluded):
    from app.config import settings

    monkeypatch.setattr(settings, "voice_live_enabled", True)
    expected = 0.0
    for offset, at in enumerate(included):
        _voice(session, at, float(offset + 1))
        expected += offset + 1
    for offset, at in enumerate(excluded):
        _voice(session, at, 10.0 + offset)
    await session.commit()
    ov = await usage_overview.compute_overview(
        session, scope="argyelan", now=NOW, tz=ZRH, date_from=day, date_to=day, admin=True)
    assert ov["paid_week_usd"] == pytest.approx(expected)
    voice = next(s for s in ov["services"] if s["id"] == "voice")
    assert voice["paid_usd"] == pytest.approx(expected)


async def test_paid_money_for_a_day_ending_today_stops_at_now(session, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "voice_live_enabled", True)
    _voice(session, NOW - timedelta(minutes=1), 3.0)
    _voice(session, NOW + timedelta(minutes=30), 7.0)
    await session.commit()
    day = date(2026, 12, 22)
    ov = await usage_overview.compute_overview(
        session, scope="argyelan", now=NOW, tz=ZRH, date_from=day, date_to=day, admin=True)
    assert ov["paid_week_usd"] == pytest.approx(3.0)


async def test_estimate_counts_only_box_hours_inside_the_period(session):
    box = await _boxes(session, first_seen=datetime(2026, 12, 1, tzinfo=UTC))
    _price(session, LOCAL_MODEL, inp=1.0, out=2.0, cache_read=0.25)
    inside = date(2026, 12, 14)
    # Inside: inferred model (USD 2), one cached hour that sets the week's
    # cache ratio, and an unpriced model (1500 unpriced tokens).
    _box_hour(session, box, datetime(2026, 12, 14, 5, tzinfo=UTC),
              model=LOCAL_MODEL, source="near", generated=1_000_000)
    _box_hour(session, box, datetime(2026, 12, 14, 6, tzinfo=UTC),
              model=LOCAL_MODEL, source="engine", prompt=1_000_000, cached=400_000)
    _box_hour(session, box, datetime(2026, 12, 14, 22, tzinfo=UTC),
              model="unpriced-model", source="engine", prompt=1_000, generated=500)
    # Outside: would add to all three estimate fields if the period were lost.
    _box_hour(session, box, datetime(2026, 12, 15, 5, tzinfo=UTC),
              model=LOCAL_MODEL, source="engine", prompt=1_000_000)
    _box_hour(session, box, datetime(2026, 12, 15, 6, tzinfo=UTC),
              model=LOCAL_MODEL, source="near", generated=2_000_000)
    _box_hour(session, box, datetime(2026, 12, 15, 7, tzinfo=UTC),
              model="unpriced-model", source="engine", prompt=2_000, generated=1_000)
    await session.commit()

    ov = await _period_overview(session, "machine", date_from=inside, date_to=inside)
    assert _source(ov, "boxes")["local"]["tokens"] == 1_000_500
    assert _source(ov, "boxes")["estimate"] == {
        "inferred_usd": pytest.approx(2.0),
        "cache_guessed_usd": 0.0,
        "unpriced_tokens": 1_500,
    }
    empty = await _period_overview(session, "machine", date_from=date(2026, 12, 16),
                                   date_to=date(2026, 12, 16))
    assert _source(empty, "boxes")["local"]["tokens"] == 0
    assert _source(empty, "boxes")["estimate"] is None


async def test_services_and_bench_stay_inside_the_period(session):
    session.add_all([
        _row(datetime(2026, 12, 13, 10, tzinfo=UTC), origin="service", out=50, cost=5.0),
        _row(datetime(2026, 12, 14, 10, tzinfo=UTC), origin="service", out=12, cost=0.25),
        _row(datetime(2026, 12, 15, 10, tzinfo=UTC), origin="service", out=100, cost=9.0),
    ])
    await session.commit()
    ov = await _period_overview(session, "argyelan", date_from=date(2026, 12, 14),
                                 date_to=date(2026, 12, 14))
    assert _source(ov, "services")["cloud"] == {"tokens": 12, "list_usd": 0.25}
    bench = next(s for s in ov["services"] if s["id"] == "bench")
    assert bench["tokens"] == 12 and bench["list_usd"] == pytest.approx(0.25)
    assert bench["measured_at"] == "2026-12-14T10:00:00+00:00"
    outside = await _period_overview(session, "argyelan", date_from=date(2026, 12, 16),
                                     date_to=date(2026, 12, 16))
    assert _source(outside, "services")["cloud"] == {"tokens": 0, "list_usd": None}
    assert all(s["id"] != "bench" for s in outside["services"])


@pytest.mark.parametrize("voice_enabled, inside_call, expected", [
    (True, False, 0.0),
    (False, False, None),
    (False, True, 12.5),
    (True, True, 12.5),
])
async def test_paid_is_zero_or_null_by_measured_voice(
        session, monkeypatch, voice_enabled, inside_call, expected):
    from app.config import settings

    monkeypatch.setattr(settings, "voice_live_enabled", voice_enabled)
    _voice(session, datetime(2026, 12, 21, 10, tzinfo=UTC), 7.0)  # outside the period
    if inside_call:
        _voice(session, datetime(2026, 12, 22, 9, tzinfo=UTC), 12.5)
    await session.commit()
    ov = await usage_overview.compute_overview(
        session, scope="argyelan", now=NOW, tz="UTC",
        date_from=date(2026, 12, 22), date_to=date(2026, 12, 22), admin=True)
    if expected is None:
        assert ov["paid_week_usd"] is None
        assert all(s["id"] != "voice" for s in ov["services"])
    else:
        assert ov["paid_week_usd"] == pytest.approx(expected)
        voice = next(s for s in ov["services"] if s["id"] == "voice")
        assert voice["paid_usd"] == pytest.approx(expected)


async def test_model_spelling_is_chosen_over_the_whole_window(session):
    session.add_all([
        _row(datetime(2026, 12, 10, 10, tzinfo=UTC), model="Org/Cloud-Model-X", out=100, cost=0.5),
        _row(datetime(2026, 12, 22, 8, tzinfo=UTC), model="CLOUD-MODEL-X", out=5, cost=0.1),
    ])
    await session.commit()
    without = await usage_overview.compute_overview(session, scope="argyelan", now=NOW, tz="UTC")
    week = await _period_overview(session, "argyelan", date_from=date(2026, 12, 21),
                                  date_to=date(2026, 12, 22))
    day = await _period_overview(session, "argyelan", date_from=date(2026, 12, 22),
                                 date_to=date(2026, 12, 22))
    for ov in (without, week, day):
        assert len(ov["models"]) == 1
        assert ov["models"][0]["model"] == "Org/Cloud-Model-X"
        assert ov["models"][0]["tokens"] == 5
        assert ov["models"][0]["list_usd"] == pytest.approx(0.1)


async def test_without_a_period_the_answer_is_todays_plus_period_null(client, monkeypatch):
    from app.config import settings
    from app.routers import system
    from tests.test_insights_page_contract import NOW as CONTRACT_NOW, STEPS, seed

    monkeypatch.setattr(usage_overview, "utcnow", lambda: CONTRACT_NOW)
    monkeypatch.setattr(system, "utcnow", lambda: CONTRACT_NOW)
    monkeypatch.setattr(settings, "voice_live_enabled", True)
    monkeypatch.setattr(settings, "ai_insights_provider", "ollama_cloud")
    await seed()
    old = json.loads(BEFORE_PERIOD.read_text(encoding="utf-8"))
    for name, role, method, path, body in STEPS:
        await _login_as(client, role)
        resp = await client.request(method, path, json=body)
        assert resp.status_code == 200, (name, resp.text)
        if not name.startswith("overview_") or name not in old:
            continue
        answer = resp.json()
        assert answer.pop("period") is None
        assert json.dumps(answer, ensure_ascii=False) == json.dumps(old[name]["answer"], ensure_ascii=False), name


@pytest.mark.parametrize("date_from, date_to", [
    (date(2026, 12, 20), None),
    (None, date(2026, 12, 20)),
    (date(2026, 12, 22), date(2026, 12, 21)),
    (date(2026, 12, 21), date(2026, 12, 23)),
    (date(2026, 12, 15), date(2026, 12, 16)),  # before the first day with days=7
])
async def test_an_impossible_period_is_refused(session, date_from, date_to):
    days = 7 if date_from == date(2026, 12, 15) else 30
    with pytest.raises(usage_overview.PeriodError):
        await usage_overview.compute_overview(
            session, scope="argyelan", now=NOW, tz="UTC", days=days,
            date_from=date_from, date_to=date_to)


async def test_the_endpoint_answers_422_for_a_bad_period_and_names_a_good_one(client, monkeypatch):
    monkeypatch.setattr(usage_overview, "utcnow", lambda: NOW)
    await _login_as(client, "admin")
    bad = [
        {"from": "2026-12-20"},
        {"to": "2026-12-20"},
        {"from": "2026-12-22", "to": "2026-12-21"},
        {"from": "2026-12-21", "to": "2026-12-23"},
        {"from": "2025-12-01", "to": "2025-12-02"},
        {"from": "2026-02-30", "to": "2026-12-22"},
    ]
    for params in bad:
        resp = await client.get("/api/v1/intelligence/overview", params={**params, "tz": "UTC"})
        assert resp.status_code == 422, (params, resp.text)
    ok = await client.get("/api/v1/intelligence/overview",
                          params={"from": "2026-12-21", "to": "2026-12-21", "tz": "UTC"})
    assert ok.status_code == 200
    assert ok.json()["period"] == {"from": "2026-12-21", "to": "2026-12-21"}


@pytest.mark.parametrize("role", ["viewer", "operator"])
async def test_a_member_gets_no_money_or_hidden_services_for_a_period(client, role, monkeypatch):
    from app.config import settings
    from app.models.secret import Secret

    monkeypatch.setattr(usage_overview, "utcnow", lambda: NOW)
    monkeypatch.setattr(settings, "voice_live_enabled", True)
    monkeypatch.setattr(settings, "ai_insights_provider", "ollama_cloud")
    from sqlmodel.ext.asyncio.session import AsyncSession
    from tests.conftest import test_engine

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add_all([
            VoiceLiveCall(ref_hash=uuid.uuid4().hex, model="realtime", started_at=NOW - timedelta(hours=2),
                          last_seen_at=NOW - timedelta(hours=1), duration_s=60, cost_usd=12.34),
            Secret(key="elevenlabs_api_key", encrypted_value="not-a-real-value"),
        ])
        await s.commit()
    await _login_as(client, role)
    resp = await client.get("/api/v1/intelligence/overview",
                            params={"from": "2026-12-21", "to": "2026-12-22", "tz": "UTC"})
    assert resp.status_code == 200
    ov = resp.json()
    assert ov["period"] == {"from": "2026-12-21", "to": "2026-12-22"}
    assert ov["paid_week_usd"] is None
    assert not {s["id"] for s in ov["services"]} & {"voice", "dictation", "ollama_cloud"}
    assert "12.34" not in json.dumps(ov)

    await _login_as(client, "admin")
    admin = (await client.get("/api/v1/intelligence/overview",
                              params={"from": "2026-12-21", "to": "2026-12-22", "tz": "UTC"})).json()
    assert admin["paid_week_usd"] == pytest.approx(12.34)
    assert {"voice", "dictation", "ollama_cloud"} <= {s["id"] for s in admin["services"]}


async def test_the_machine_switch_works_for_a_period(client, monkeypatch):
    from sqlmodel.ext.asyncio.session import AsyncSession
    from tests.conftest import test_engine

    monkeypatch.setattr(usage_overview, "utcnow", lambda: NOW)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        box = await _boxes(s, first_seen=datetime(2026, 12, 1, tzinfo=UTC))
        _box_hour(s, box, datetime(2026, 12, 21, 5, tzinfo=UTC),
                  model=LOCAL_MODEL, source="engine", prompt=1_000, cached=500, generated=77)
        s.add(_row(datetime(2026, 12, 22, 9, 0, tzinfo=UTC), origin="terminal", out=999, cost=4.0))
        s.add(_row(datetime(2026, 12, 22, 9, 0, tzinfo=UTC), origin="chat", out=1, cost=0.5))
        await s.commit()
    params = {"from": "2026-12-21", "to": "2026-12-22", "tz": "UTC"}
    await _switch(True)
    await _login_as(client, "admin")
    on = (await client.get("/api/v1/intelligence/overview", params=params)).json()
    assert on["scope"] == "machine"
    assert _source(on, "terminal")["cloud"]["tokens"] == 999
    assert _source(on, "chats")["cloud"]["tokens"] == 1
    assert _source(on, "boxes")["local"]["tokens"] == 77

    await _login_as(client, "viewer")
    member = (await client.get("/api/v1/intelligence/overview", params=params)).json()
    assert member["scope"] == "argyelan"
    assert _source(member, "terminal") is None
    assert _source(member, "chats")["cloud"]["tokens"] == 1

    await _switch(False)
    await _login_as(client, "admin")
    off = (await client.get("/api/v1/intelligence/overview", params=params)).json()
    assert off["scope"] == "argyelan"
    assert _source(off, "terminal") is None
