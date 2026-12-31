"""A runtime's stored API key stays with the address it was entered for.

PATCH /runtimes/db/{slug} that moves the endpoint to another scheme, host or
port unbinds the key unless the same request names one. Every check goes
through the real route; the last one through the credential resolver that
feeds agents and probes. Addresses are documentation addresses (RFC 2606).
"""
import uuid

import pytest
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.activity import ActivityEvent
from app.models.runtime import Runtime
from app.models.secret import Secret
from app.services.encryption import encrypt
from app.services.harness_compat import resolve_provider_credentials
from tests.conftest import test_engine

OLD = "https://models.example.com/v1"
KEY = "sk-test-old-address"


async def _seed(endpoint: str = OLD, with_key: bool = True) -> tuple[str, uuid.UUID | None]:
    slug = f"rt-{uuid.uuid4().hex[:8]}"
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        secret = None
        if with_key:
            secret = Secret(key=f"k-{slug}", encrypted_value=encrypt(KEY))
            s.add(secret)
            await s.flush()
        s.add(Runtime(
            slug=slug, display_name="Box model", runtime_type="openai_compatible",
            endpoint=endpoint, api_key_secret_id=secret.id if secret else None,
        ))
        await s.commit()
        return slug, secret.id if secret else None


async def _row(slug: str) -> Runtime:
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        return (await s.exec(select(Runtime).where(Runtime.slug == slug))).one()


async def _detach_events() -> list[ActivityEvent]:
    async with AsyncSession(test_engine) as s:
        return list((await s.exec(
            select(ActivityEvent).where(ActivityEvent.event_type == "runtime.api_key_unbound")
        )).all())


@pytest.mark.parametrize("new", [
    "https://other.example.net/v1",             # host
    "https://models.example.com:8443/v1",       # port
    "http://models.example.com/v1",             # same name, now in clear text
    "http://models.example.com:443/v1",         # scheme alone
    "https://models.example.com@other.example.net/v1",  # old name as user part
])
async def test_moving_the_address_unbinds_the_key(auth_client, new):
    slug, _ = await _seed()

    res = await auth_client.patch(f"/api/v1/runtimes/db/{slug}", json={"endpoint": new})

    assert res.status_code == 200, res.text
    assert res.json()["api_key_unbound"] is True
    assert res.json()["api_key_secret_id"] is None
    row = await _row(slug)
    assert (row.endpoint, row.api_key_secret_id) == (new, None)
    events = await _detach_events()
    assert [e.severity for e in events] == ["warning"]
    assert slug in events[0].title


@pytest.mark.parametrize("new", [
    "https://models.example.com/openai/v1",     # path only
    "https://MODELS.example.com:443/v1/",       # same place, written differently
    f"  {OLD}  ",
])
async def test_same_address_keeps_the_key(auth_client, new):
    slug, secret_id = await _seed()

    res = await auth_client.patch(f"/api/v1/runtimes/db/{slug}", json={"endpoint": new})

    assert res.status_code == 200, res.text
    assert res.json()["api_key_unbound"] is False
    assert (await _row(slug)).api_key_secret_id == secret_id
    assert await _detach_events() == []


async def test_key_named_in_the_same_request_moves_along(auth_client):
    slug, secret_id = await _seed()

    res = await auth_client.patch(
        f"/api/v1/runtimes/db/{slug}",
        json={"endpoint": "https://other.example.net/v1", "api_key_secret_id": str(secret_id)},
    )

    assert res.status_code == 200, res.text
    assert res.json()["api_key_unbound"] is False
    assert (await _row(slug)).api_key_secret_id == secret_id


async def test_second_identical_patch_changes_nothing_more(auth_client):
    slug, secret_id = await _seed()
    body = {"endpoint": "https://other.example.net/v1"}

    await auth_client.patch(f"/api/v1/runtimes/db/{slug}", json=body)
    again = await auth_client.patch(f"/api/v1/runtimes/db/{slug}", json=body)

    assert again.status_code == 200
    assert again.json()["api_key_unbound"] is False
    assert len(await _detach_events()) == 1
    # Moving back does not revive the key by itself.
    await auth_client.patch(f"/api/v1/runtimes/db/{slug}", json={"endpoint": OLD})
    assert (await _row(slug)).api_key_secret_id is None


async def test_runtime_without_a_key_reports_nothing(auth_client):
    slug, _ = await _seed(with_key=False)

    res = await auth_client.patch(
        f"/api/v1/runtimes/db/{slug}", json={"endpoint": "https://other.example.net/v1"}
    )

    assert res.json()["api_key_unbound"] is False
    assert await _detach_events() == []


async def test_old_row_without_scheme_counts_as_moved_when_rewritten(auth_client):
    slug, secret_id = await _seed(endpoint="models.example.com:8000/v1")

    untouched = await auth_client.patch(
        f"/api/v1/runtimes/db/{slug}", json={"display_name": "Renamed"}
    )
    assert untouched.json()["api_key_unbound"] is False
    assert (await _row(slug)).api_key_secret_id == secret_id

    res = await auth_client.patch(
        f"/api/v1/runtimes/db/{slug}", json={"endpoint": "other.example.net:8000/v1"}
    )
    assert res.json()["api_key_unbound"] is True


async def test_refused_patch_keeps_address_and_key(auth_client):
    slug, secret_id = await _seed()

    res = await auth_client.patch(
        f"/api/v1/runtimes/db/{slug}",
        json={"endpoint": "https://other.example.net/v1", "host_id": str(uuid.uuid4())},
    )

    assert res.status_code >= 400
    row = await _row(slug)
    assert (row.endpoint, row.api_key_secret_id) == (OLD, secret_id)


async def test_no_request_to_the_new_address_carries_the_old_key(auth_client):
    slug, _ = await _seed()
    async with AsyncSession(test_engine) as s:
        assert await resolve_provider_credentials(s, None, await _row(slug)) == {
            "OPENAI_API_KEY": KEY
        }

    await auth_client.patch(
        f"/api/v1/runtimes/db/{slug}", json={"endpoint": "https://other.example.net/v1"}
    )

    async with AsyncSession(test_engine) as s:
        assert await resolve_provider_credentials(s, None, await _row(slug)) == {}
