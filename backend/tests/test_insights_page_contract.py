"""The Insights page and the counting switch against the real routes.

The page's own functions (frontend-v2/src/lib/api.ts) and these routes are
tied together by one recorded file: the frontend test sends every request and
compares it with the file, this test replays the same requests on the real
FastAPI app and compares the answers. A field renamed, a body the server
refuses or a new source turns one of the two red.

    MC_RECORD=1 pytest tests/test_insights_page_contract.py    # write it anew

All numbers are invented.
"""
from __future__ import annotations

import json
import os
import random
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.host import Host
from app.models.model_usage import ModelPrice, ModelUsageEvent
from app.models.runtime import Runtime
from app.models.runtime_token import RuntimeTokenCounter, RuntimeTokenHour
from app.models.secret import Secret
from app.models.usage_read import UsageRead
from app.models.voice_live_call import VoiceLiveCall
from app.routers import system
from app.services import usage_overview
from app.services.token_harvester import COST_COLUMNS
from tests.conftest import test_engine
from tests.test_usage_overview import _login_as

RECORDED = Path(__file__).resolve().parents[2] / "frontend-v2/src/lib/__tests__/recorded/insights.json"
UTC = timezone.utc
NOW = datetime(2026, 12, 23, 15, 0, tzinfo=UTC)  # a Wednesday
SCOPE = "/api/v1/intelligence/usage-scope"
OVERVIEW = "/api/v1/intelligence/overview?days={}&weeks={}&tz=Europe%2FBerlin"

#: name, role, method, path, body: in this order, the switch keeps its state.
STEPS = [
    ("scope_as_shipped", "admin", "GET", SCOPE, None),
    ("overview_off", "admin", "GET", OVERVIEW.format(14, 3), None),
    ("switch_on", "admin", "PUT", SCOPE, {"machine": True}),
    ("overview_on", "admin", "GET", OVERVIEW.format(371, 12), None),
    ("overview_period", "admin", "GET",
     OVERVIEW.format(371, 12) + "&from=2026-12-14&to=2026-12-20", None),
    ("overview_member", "viewer", "GET", OVERVIEW.format(14, 3), None),
    ("home_member", "viewer", "GET", "/api/v1/system/daily-metrics?tz=Europe%2FBerlin", None),
    ("switch_off", "admin", "PUT", SCOPE, {"machine": False}),
]


async def seed(now: datetime = NOW) -> None:
    """Ten weeks of invented usage: chats and benchmarks (cloud and own box),
    the terminal, requests straight to the box, a model without a price, one
    paid voice call, a dictation key."""
    rnd = random.Random(20261223)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        box = Host(slug="box-a", display_name="Box A", kind="agent")
        s.add(box)
        await s.flush()
        s.add_all([
            Runtime(slug="rt-a", display_name="A", runtime_type="openai_compatible", is_slot=True,
                    endpoint="http://box-a.invalid:8000/v1", model_identifier="DeepSeek-V4.1-Flash", host_id=box.id),
            RuntimeTokenCounter(host_id=box.id, engine="vllm", first_seen_at=now - timedelta(days=60),
                                updated_at=now - timedelta(minutes=5), gap_s=300, prev_gap_s=300),
            UsageRead(reader="chats", measured_at=now - timedelta(minutes=3), gap_s=460, prev_gap_s=455),
            UsageRead(reader="terminal", measured_at=now - timedelta(minutes=3), gap_s=460, prev_gap_s=455),
            VoiceLiveCall(ref_hash="0" * 32, model="realtime", started_at=now - timedelta(hours=2),
                          last_seen_at=now - timedelta(hours=1), duration_s=60, cost_usd=0.29),
            Secret(key="elevenlabs_api_key", encrypted_value="not-a-real-value"),
            ModelPrice(model_pattern="DeepSeek-V4.1-Flash", input_per_mtok=0.5, output_per_mtok=2.0,
                       cache_read_per_mtok=0.05, cache_write_per_mtok=0.0, valid_from=now - timedelta(days=90)),
        ])
        kinds = [
            # origin, model, local, tokens up to, USD per token
            ("chat", "DeepSeek-V4.1-Flash", True, 450_000, 0.000003),
            ("chat", "claude-sonnet-5-5", False, 600_000, 0.00008),
            ("chat", "new-model-without-price", False, 90_000, None),
            ("terminal", "claude-opus-5-6", False, 9_000_000, 0.00014),
            ("terminal", "claude-haiku-5-5", False, 1_500_000, 0.00003),
            ("service", "claude-opus-5-6", False, 250_000, 0.00014),
            ("service", "DeepSeek-V4.1-Flash", True, 300_000, 0.0),
        ]
        for day in range(70):
            for origin, model, local, most, usd in kinds:
                if origin == "terminal" and day > 65:
                    continue
                at = now - timedelta(days=day, hours=rnd.randint(1, 9))
                tokens = rnd.randint(1, most)
                s.add(ModelUsageEvent(
                    harness="test", model=model, session_id="s", message_uuid=uuid.uuid4().hex, input_tokens=5,
                    output_tokens=tokens, cache_read_tokens=0, cache_write_tokens=0,
                    cost_usd=None if usd is None else round(tokens * usd, 4),
                    # All of it for the answer; Haiku's split is not known (booked before it was stored).
                    **({} if usd is None or "haiku" in model else dict.fromkeys(COST_COLUMNS[1:], 0.0)), ts=at, source_file="f",
                    origin=origin, locality="local" if local else "cloud", box_host_id=box.id if local else None))
        for hour in range(0, 24 * 59, 7):
            at = (now - timedelta(hours=hour)).replace(minute=0, second=0, microsecond=0)
            # Most hours know their model, some took it from a chat nearby, a few have none.
            source = ("engine", "runtime", "near", None)[(hour // 7) % 4]
            s.add(RuntimeTokenHour(host_id=box.id, engine="vllm", hour=at, prompt_tokens=600_000, cached_tokens=400_000,
                                   generated_tokens=rnd.randint(300_000, 900_000), model_source=source,
                                   model="DeepSeek-V4.1-Flash" if source else None))
        await s.commit()


async def test_the_page_s_requests_get_the_recorded_answers(client, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(usage_overview, "utcnow", lambda: NOW)
    monkeypatch.setattr(system, "utcnow", lambda: NOW)
    monkeypatch.setattr(settings, "voice_live_enabled", True)
    monkeypatch.setattr(settings, "ai_insights_provider", "ollama_cloud")
    await seed()

    got = {}
    for name, role, method, path, body in STEPS:
        await _login_as(client, role)
        resp = await client.request(method, path, json=body)
        assert resp.status_code == 200, (name, resp.text)
        got[name] = {"method": method, "path": path, "body": body, "answer": resp.json()}

    # Home names the moment it was asked, and the board's own counters.
    home = got["home_member"]["answer"] = {"usage_week": got["home_member"]["answer"]["usage_week"]}

    # The recording holds every case the page has words for.
    on, member = got["overview_on"]["answer"], got["overview_member"]["answer"]
    assert {s["id"] for s in on["sources"]} == {"chats", "terminal", "boxes", "services"}
    assert {s["id"] for s in on["services"]} == {"bench", "voice", "dictation", "ollama_cloud"}
    assert any(m["model"] == "unknown" and m["list_usd"] is None for m in on["models"])
    boxes = next(s for s in on["sources"] if s["id"] == "boxes")
    assert boxes["local"]["list_usd"] > 0 and boxes["estimate"]["inferred_usd"] > 0
    assert boxes["estimate"]["unpriced_tokens"] > 0
    parts = {m["model"]: m.get("parts") for m in on["models"]}
    assert parts["claude-haiku-5-5"] is None and {p["kind"] for p in parts["claude-opus-5-6"]} == {"answer", "fresh"}
    assert {p["list_usd"] for p in parts["new-model-without-price"]} == {None}
    week = member["weeks"][-1]
    assert home["usage_week"]["tokens"] == week["cloud"]["tokens"] + week["local"]["tokens"]
    assert member["scope"] == "argyelan" and member["paid_week_usd"] is None
    period = got["overview_period"]["answer"]
    assert period["period"] == {"from": "2026-12-14", "to": "2026-12-20"}
    assert set(period) == set(on)

    if os.environ.get("MC_RECORD"):
        RECORDED.parent.mkdir(parents=True, exist_ok=True)
        # One day, week or source per line: a change stays readable in a diff.
        text = json.dumps(got, indent=1, ensure_ascii=False)
        RECORDED.write_text(_one_line_per_entry(text) + "\n", encoding="utf-8")
    assert got == json.loads(RECORDED.read_text(encoding="utf-8")), "record anew: MC_RECORD=1"


def _one_line_per_entry(text: str) -> str:
    """Joins what lies deeper than an entry of a list in an answer."""
    out: list[str] = []
    for line in text.split("\n"):
        depth = len(line) - len(line.lstrip(" "))
        if depth > 4 or (depth == 4 and line.strip()[0] in "}]"):
            out[-1] += (" " if out[-1][-1] == "," else "") + line.strip()
        else:
            out.append(line)
    return "\n".join(out)
