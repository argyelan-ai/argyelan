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
ZRH = "Europe/Zurich"
MARKER = "Qx8PrivateTitleZ3"

# Tuesday 2026-12-22, 10:00 UTC — the week began Monday 2026-12-21.
NOW = datetime(2026, 12, 22, 10, 0, tzinfo=UTC)

LOCAL_MODEL = "box-model-a"
LOCAL_ELSEWHERE = "box-model-b"  # served by a box whose counter is never read
CLOUD_MODEL = "cloud-model-x"


def _row(ts: datetime, *, origin: str = "chat", model: str = CLOUD_MODEL, out: int = 10,
         inp: int = 1, cache_read: int = 0, cache_write: int = 0, cost: float | None = 0.5,
         locality: str | None = None, harness: str = "cli-bridge", source_file: str = "f",
         session_id: str = "s") -> ModelUsageEvent:
    return ModelUsageEvent(
        harness=harness, model=model, session_id=session_id, message_uuid=uuid.uuid4().hex,
        input_tokens=inp, output_tokens=out, cache_read_tokens=cache_read,
        cache_write_tokens=cache_write, cost_usd=cost, ts=ts, source_file=source_file,
        origin=origin, locality=locality,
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
    # 23:30 UTC on the 21st is already the 22nd in Zurich.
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
        _row(h + timedelta(minutes=5), origin="chat", model=LOCAL_MODEL, out=100, cost=0.0),
        _row(h + timedelta(minutes=6), origin="terminal", model=LOCAL_MODEL, out=200, cost=0.0),
        _row(h + timedelta(minutes=7), origin="service", model=LOCAL_MODEL, out=50, cost=0.0),
        # ran on the box without a counter: never taken from this box
        _row(h + timedelta(minutes=8), origin="chat", model=LOCAL_ELSEWHERE, out=70, cost=0.0),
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
    session.add(_row(h + timedelta(minutes=1), model=LOCAL_MODEL, out=500, cost=0.0))
    await session.commit()
    assert _source(await _overview(session, "machine"), "boxes")["local"]["tokens"] == 0


async def test_an_answer_across_the_hour_edge_counts_once(session):
    """Row booked at 08:59, box reading of it booked at 09:00 (and the other
    way round): neighbouring hours net out, nothing is counted twice."""
    host = await _boxes(session, first_seen=NOW - timedelta(days=30))
    _hour(session, host, datetime(2026, 12, 22, 9, tzinfo=UTC), generated=300)
    session.add(_row(datetime(2026, 12, 22, 8, 59, tzinfo=UTC), model=LOCAL_MODEL, out=300, cost=0.0))
    _hour(session, host, datetime(2026, 12, 22, 4, tzinfo=UTC), generated=80)
    session.add(_row(datetime(2026, 12, 22, 5, 1, tzinfo=UTC), model=LOCAL_MODEL, out=80, cost=0.0))
    await session.commit()
    assert _source(await _overview(session, "machine"), "boxes")["local"]["tokens"] == 0


async def test_a_deficit_does_not_eat_later_hours(session):
    host = await _boxes(session, first_seen=NOW - timedelta(days=30))
    session.add(_row(datetime(2026, 12, 22, 1, 30, tzinfo=UTC), model=LOCAL_MODEL, out=500, cost=0.0))
    _hour(session, host, datetime(2026, 12, 22, 5, tzinfo=UTC), generated=40)
    await session.commit()
    assert _source(await _overview(session, "machine"), "boxes")["local"]["tokens"] == 40


async def test_rows_before_the_first_box_reading_are_not_taken_from_it(session):
    host = await _boxes(session, first_seen=datetime(2026, 12, 22, 6, 30, tzinfo=UTC))
    session.add(_row(datetime(2026, 12, 22, 5, 50, tzinfo=UTC), model=LOCAL_MODEL, out=60, cost=0.0))
    _hour(session, host, datetime(2026, 12, 22, 6, tzinfo=UTC), generated=100)
    await session.commit()
    assert _source(await _overview(session, "machine"), "boxes")["local"]["tokens"] == 100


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


# Around midnight and a week change in Zurich, on the autumn clock change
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
    for _ in range(400):
        ts = now - timedelta(minutes=rnd.randint(0, 60 * 24 * 12))
        model = rnd.choice([CLOUD_MODEL, "unpriced-model", LOCAL_MODEL, LOCAL_ELSEWHERE])
        cost = None if model == "unpriced-model" or rnd.random() < 0.1 else round(rnd.random(), 3)
        session.add(_row(ts, origin=rnd.choice(["chat", "terminal", "service", "chat"]),
                         model=model, out=rnd.randint(0, 900), inp=rnd.randint(0, 50), cost=cost,
                         locality=rnd.choice([None, None, "local", "cloud"])))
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


async def test_measured_at_and_stale(session):
    session.add(UsageRead(reader="chats", measured_at=NOW - timedelta(minutes=2)))
    session.add(UsageRead(reader="terminal", measured_at=NOW - timedelta(minutes=30)))
    await _boxes(session, first_seen=NOW - timedelta(days=3), read_at=NOW - timedelta(minutes=4))
    ov = await _overview(session, "machine")
    chats, terminal, boxes = (_source(ov, i) for i in ("chats", "terminal", "boxes"))
    assert chats["measured_at"] == (NOW - timedelta(minutes=2)).isoformat() and not chats["stale"]
    assert terminal["stale"] is True  # three passes (7.5 min) missed
    assert boxes["measured_at"] == (NOW - timedelta(minutes=4)).isoformat() and not boxes["stale"]


async def test_a_box_not_read_for_three_rounds_is_stale(session):
    await _boxes(session, first_seen=NOW - timedelta(days=3), read_at=NOW - timedelta(minutes=16))
    assert _source(await _overview(session, "machine"), "boxes")["stale"] is True


@pytest.mark.parametrize("off", ["host", "runtime"])
async def test_a_box_switched_off_on_purpose_is_not_stale(session, off):
    await _boxes(session, first_seen=NOW - timedelta(days=3), read_at=NOW - timedelta(days=1),
                 host_enabled=off != "host", runtime_enabled=off != "runtime")
    boxes = _source(await _overview(session, "machine"), "boxes")
    assert boxes["stale"] is False
    assert boxes["measured_at"] == (NOW - timedelta(days=1)).isoformat()


async def test_a_never_read_source_is_stale_only_when_it_should_answer(session):
    ov = await _overview(session, "machine")
    assert _source(ov, "chats")["stale"] is True and _source(ov, "chats")["measured_at"] is None
    assert _source(ov, "terminal")["stale"] is True
    assert _source(ov, "boxes")["stale"] is False  # no box to read


async def test_a_pass_with_nothing_new_still_moves_measured_at(session, tmp_path):
    from app.services.token_harvester import run_harvest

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
    ov = await _overview(session)
    assert ov["paid_week_usd"] == pytest.approx(0.42)
    voice = next(s for s in ov["services"] if s["id"] == "voice")
    assert voice["measured"] is True and voice["paid_usd"] == pytest.approx(0.42)
    assert voice["tokens"] is None and voice["list_usd"] is None
    assert ov["days"][-1]["cloud"]["list_usd"] == 1.0
    assert ov["weeks"][-1]["cloud"]["list_usd"] == 1.0


async def test_no_voice_set_up_means_paid_unknown(session, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "voice_live_enabled", False)
    ov = await _overview(session)
    assert ov["paid_week_usd"] is None
    assert all(s["id"] != "voice" for s in ov["services"])


async def test_a_service_nobody_can_measure_says_so(session, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "ai_insights_provider", "ollama_cloud")
    ov = await _overview(session)
    cloud = next(s for s in ov["services"] if s["id"] == "ollama_cloud")
    assert cloud == {"id": "ollama_cloud", "name": "Ollama Cloud", "measured": False,
                     "measured_at": None, "tokens": None, "list_usd": None, "paid_usd": None}


async def test_dictation_with_a_cloud_key_is_listed_as_not_measured(session):
    from app.models.secret import Secret

    assert all(s["id"] != "dictation" for s in (await _overview(session))["services"])
    session.add(Secret(key="elevenlabs_api_key", encrypted_value="not-a-real-value"))
    await session.commit()
    dictation = next(s for s in (await _overview(session))["services"] if s["id"] == "dictation")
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
    resp = await auth_client.get("/api/v1/intelligence/overview?days=371&weeks=12&tz=Europe/Zurich")
    assert resp.status_code == 200
    ov = resp.json()
    assert set(ov) == {"generated_at", "tz", "scope", "complete_since", "paid_week_usd", "days",
                       "weeks", "sources", "services", "models"}
    assert len(ov["days"]) == 371 and len(ov["weeks"]) == 12
    assert set(ov["days"][0]) == {"date", "cloud", "local"}
    assert set(ov["weeks"][0]) == {"week", "week_start", "cloud", "local"}
    for s in ov["sources"]:
        assert set(s) == {"id", "cloud", "local", "measured_at", "stale"}


async def test_the_endpoint_refuses_an_unknown_zone_and_needs_a_login(client, auth_client):
    assert (await auth_client.get("/api/v1/intelligence/overview?tz=Mars/Olympus")).status_code == 422
    client.headers.pop("Authorization", None)
    assert (await client.get("/api/v1/intelligence/overview")).status_code in (401, 403)
