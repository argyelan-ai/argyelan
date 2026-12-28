"""Tests for model_prices CRUD + unmatched + recompute (admin-only)."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient

from app.models.model_usage import ModelPrice, ModelUsageEvent


# ── Fixtures ──────────────────────────────────────────────────────────────

@pytest.fixture
def price_payload():
    return {
        "model_pattern": "claude-sonnet-4-*",
        "input_per_mtok": 3.0,
        "output_per_mtok": 15.0,
        "cache_read_per_mtok": 0.3,
        "cache_write_per_mtok": 3.75,
        "priority": 80,
        "valid_from": "2026-01-01T00:00:00Z",
        "note": "Test price",
    }


# ── GET /model-prices ─────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_list_prices_admin_ok(auth_client: AsyncClient, session, price_payload):
    """Admin can list prices."""
    price = ModelPrice(
        id=uuid.uuid4(),
        model_pattern="claude-opus-4-*",
        input_per_mtok=15.0,
        output_per_mtok=75.0,
        cache_read_per_mtok=1.5,
        cache_write_per_mtok=18.75,
        priority=90,
        valid_from=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    session.add(price)
    await session.commit()

    resp = await auth_client.get("/api/v1/model-prices")
    assert resp.status_code == 200
    data = resp.json()
    assert isinstance(data, list)
    assert any(p["model_pattern"] == "claude-opus-4-*" for p in data)


@pytest.mark.asyncio
async def test_list_prices_unauthenticated_fails(client: AsyncClient):
    """No token → 401."""
    resp = await client.get("/api/v1/model-prices")
    assert resp.status_code in (401, 403)


# ── POST /model-prices ────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_create_price_admin(auth_client: AsyncClient, price_payload):
    """Admin can create a price."""
    resp = await auth_client.post("/api/v1/model-prices", json=price_payload)
    assert resp.status_code == 201
    data = resp.json()
    assert data["model_pattern"] == "claude-sonnet-4-*"
    assert data["input_per_mtok"] == 3.0
    assert "id" in data


@pytest.mark.asyncio
async def test_create_price_unauthenticated_fails(client: AsyncClient, price_payload):
    """No token → 401."""
    resp = await client.post("/api/v1/model-prices", json=price_payload)
    assert resp.status_code in (401, 403)


# ── PATCH /model-prices/{id} ──────────────────────────────────────────────

@pytest.mark.asyncio
async def test_update_price_admin(auth_client: AsyncClient, session):
    """Admin can update a price."""
    price = ModelPrice(
        id=uuid.uuid4(),
        model_pattern="qwen*",
        input_per_mtok=0.0,
        output_per_mtok=0.0,
        cache_read_per_mtok=0.0,
        cache_write_per_mtok=0.0,
        priority=10,
        valid_from=datetime(2026, 1, 1, tzinfo=timezone.utc),
        note="local",
    )
    session.add(price)
    await session.commit()

    resp = await auth_client.patch(
        f"/api/v1/model-prices/{price.id}",
        json={"note": "updated note", "priority": 20},
    )
    assert resp.status_code == 200
    assert resp.json()["note"] == "updated note"
    assert resp.json()["priority"] == 20


@pytest.mark.asyncio
async def test_update_price_not_found(auth_client: AsyncClient):
    """404 when the price doesn't exist."""
    resp = await auth_client.patch(
        f"/api/v1/model-prices/{uuid.uuid4()}",
        json={"note": "x"},
    )
    assert resp.status_code == 404


# ── DELETE /model-prices/{id} ─────────────────────────────────────────────

@pytest.mark.asyncio
async def test_delete_price_admin(auth_client: AsyncClient, session):
    """Admin can delete a price."""
    price = ModelPrice(
        id=uuid.uuid4(),
        model_pattern="to-delete-*",
        input_per_mtok=0.0,
        output_per_mtok=0.0,
        cache_read_per_mtok=0.0,
        cache_write_per_mtok=0.0,
        priority=5,
        valid_from=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    session.add(price)
    await session.commit()

    resp = await auth_client.delete(f"/api/v1/model-prices/{price.id}")
    assert resp.status_code == 204

    resp2 = await auth_client.get("/api/v1/model-prices")
    assert not any(p["id"] == str(price.id) for p in resp2.json())


# ── GET /model-prices/unmatched ───────────────────────────────────────────

@pytest.mark.asyncio
async def test_unmatched_models(auth_client: AsyncClient, session):
    """Models in model_usage_events without a matching price pattern → unmatched."""
    # Seed: one price for claude-*, no price for minimax-*
    price = ModelPrice(
        id=uuid.uuid4(),
        model_pattern="claude-*",
        input_per_mtok=3.0,
        output_per_mtok=15.0,
        cache_read_per_mtok=0.3,
        cache_write_per_mtok=3.75,
        priority=80,
        valid_from=datetime(2020, 1, 1, tzinfo=timezone.utc),
    )
    session.add(price)

    # Dynamic instead of frozen — a fixed date would eventually fall
    # outside the days=30 window of the costs endpoints (time-bomb bug).
    now = datetime.now(timezone.utc) - timedelta(days=1)
    # An event with a known model (claude) → NOT unmatched
    e1 = ModelUsageEvent(
        id=uuid.uuid4(),
        harness="cli-bridge",
        model="claude-sonnet-4-6",
        session_id="s1",
        message_uuid="um-001",
        input_tokens=100,
        output_tokens=50,
        cache_read_tokens=0,
        cache_write_tokens=0,
        ts=now,
        source_file="/f1.jsonl",
    )
    # An event with an unknown model (minimax) → unmatched
    e2 = ModelUsageEvent(
        id=uuid.uuid4(),
        harness="cli-bridge",
        model="minimax-m2.7",
        session_id="s2",
        message_uuid="um-002",
        input_tokens=28000,
        output_tokens=1000,
        cache_read_tokens=0,
        cache_write_tokens=0,
        ts=now,
        source_file="/f2.jsonl",
    )
    session.add(e1)
    session.add(e2)
    await session.commit()

    resp = await auth_client.get("/api/v1/model-prices/unmatched")
    assert resp.status_code == 200
    data = resp.json()
    models = [m["model"] for m in data]
    assert "minimax-m2.7" in models
    assert "claude-sonnet-4-6" not in models
    # Event count and token sums
    mm = next(m for m in data if m["model"] == "minimax-m2.7")
    assert mm["event_count"] >= 1
    assert mm["total_input_tokens"] >= 28000


# ── POST /model-prices/recompute ──────────────────────────────────────────

@pytest.mark.asyncio
async def test_recompute_costs(auth_client: AsyncClient, session):
    """recompute recalculates cost_usd for all events using the current price table."""
    price = ModelPrice(
        id=uuid.uuid4(),
        model_pattern="claude-sonnet-4-*",
        input_per_mtok=3.0,
        output_per_mtok=15.0,
        cache_read_per_mtok=0.0,
        cache_write_per_mtok=0.0,
        priority=80,
        valid_from=datetime(2020, 1, 1, tzinfo=timezone.utc),
    )
    session.add(price)

    # Dynamic instead of frozen — a fixed date would eventually fall
    # outside the days=30 window of the costs endpoints (time-bomb bug).
    now = datetime.now(timezone.utc) - timedelta(days=1)
    event = ModelUsageEvent(
        id=uuid.uuid4(),
        harness="cli-bridge",
        model="claude-sonnet-4-6",
        session_id="s-rc",
        message_uuid="rc-001",
        input_tokens=1_000_000,
        output_tokens=0,
        cache_read_tokens=0,
        cache_write_tokens=0,
        cost_usd=None,  # Not computed yet
        ts=now,
        source_file="/f.jsonl",
    )
    session.add(event)
    await session.commit()

    resp = await auth_client.post("/api/v1/model-prices/recompute", json={})
    assert resp.status_code == 200
    data = resp.json()
    assert data["updated"] >= 1

    # Event must now have cost_usd=3.0 (1M input * $3.0/Mtok)
    # expire_on_commit=False → session caches the old state.
    # expire_all() is synchronous (no await needed).
    from sqlmodel import select
    from app.models.model_usage import ModelUsageEvent as MUE
    session.expire_all()
    result = await session.exec(select(MUE).where(MUE.message_uuid == "rc-001"))
    e = result.one()
    assert e.cost_usd is not None
    assert abs(e.cost_usd - 3.0) < 0.001


@pytest.mark.asyncio
async def test_the_zero_fallback_is_no_price(auth_client: AsyncClient, session):
    """"*" at 0 USD: the model shows as unmatched and recompute turns its 0
    into "no price". A model priced at 0 on purpose stays at 0, a stored cost
    without a price row stays."""
    epoch = datetime(2020, 1, 1, tzinfo=timezone.utc)
    for pattern in ("*", "qwen*"):
        session.add(ModelPrice(id=uuid.uuid4(), model_pattern=pattern, priority=0, valid_from=epoch))
    for uuid_, model, stored in (("f1", "grok-4.7", 0.0), ("f2", "qwen3", 0.0), ("f3", "paid-run", 0.7)):
        session.add(ModelUsageEvent(
            id=uuid.uuid4(), harness="cli-bridge", model=model, session_id="s", message_uuid=uuid_,
            input_tokens=10, output_tokens=5, cost_usd=stored, source_file="/f",
            ts=datetime.now(timezone.utc) - timedelta(days=1)))
    await session.commit()

    resp = await auth_client.get("/api/v1/model-prices/unmatched")
    assert {m["model"] for m in resp.json()} == {"grok-4.7", "paid-run"}

    for updated in (1, 0):
        resp = await auth_client.post("/api/v1/model-prices/recompute", json={})
        assert resp.json() == {"updated": updated}
    session.expire_all()
    from sqlmodel import select
    costs = {e.model: e.cost_usd for e in (await session.exec(select(ModelUsageEvent))).all()}
    assert costs == {"grok-4.7": None, "qwen3": 0.0, "paid-run": 0.7}


def test_a_fallback_with_a_real_price_counts():
    from app.services.token_harvester import match_price

    price = ModelPrice(id=uuid.uuid4(), model_pattern="*", input_per_mtok=1.0,
                       valid_from=datetime(2020, 1, 1, tzinfo=timezone.utc))
    assert match_price("anything", datetime.now(timezone.utc), [price])["input_per_mtok"] == 1.0
