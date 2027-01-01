"""A runtime's stored API key stays with the address it was entered for.

PATCH /runtimes/db/{slug} that moves the endpoint to another scheme, host or
port unbinds the key unless the same request names one. Every check goes
through the real route; the last one through the credential resolver that
feeds agents and probes. Addresses are documentation addresses (RFC 2606).
"""
import asyncio
import uuid

import pytest
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.activity import ActivityEvent
from app.models.host import Host
from app.models.runtime import Runtime
from app.models.secret import Secret
from app.routers import runtimes as runtimes_router
from app.services.encryption import encrypt
from app.services.harness_compat import resolve_provider_credentials
from tests.conftest import test_engine

OLD = "https://models.example.com/v1"
KEY = "sk-test-old-address"


async def _seed(
    endpoint: str = OLD, with_key: bool = True, host_id: uuid.UUID | None = None
) -> tuple[str, uuid.UUID | None]:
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
            host_id=host_id,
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
    # httpx reads the old host here, a JavaScript client the other one.
    "https://other.example.net\\@models.example.com/v1",
    "https://xn--a/v1",                          # host no client can decode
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
    # The interface has no key field for an existing runtime: name the way that exists.
    assert "api_key_secret_id" in events[0].title


@pytest.mark.parametrize("new", [
    "https://models.example.com/openai/v1",     # path only
    "https://MODELS.example.com:443/v1/",       # same place, written differently
    f"  {OLD}  ",
    "HTTPS://MODELS.EXAMPLE.COM:443/v1",        # httpx keeps the port here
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


@pytest.mark.parametrize("old, new", [
    ("https://xn--a/v1", "https://models.example.com/v1"),   # repairing the row
    ("https://a.example.com:port/v1", "https://b.example.net:port/v1"),  # both unreadable
])
async def test_unreadable_stored_address_can_be_changed_and_unbinds(auth_client, old, new):
    slug, secret_id = await _seed(endpoint=old)

    renamed = await auth_client.patch(
        f"/api/v1/runtimes/db/{slug}", json={"display_name": "Renamed"}
    )
    assert renamed.status_code == 200, renamed.text
    assert (await _row(slug)).api_key_secret_id == secret_id

    res = await auth_client.patch(f"/api/v1/runtimes/db/{slug}", json={"endpoint": new})
    assert res.status_code == 200, res.text
    assert res.json()["api_key_unbound"] is True


async def test_runtime_bound_to_a_box_unbinds_too(auth_client):
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        host = Host(display_name="Box A", slug="box-a", kind="ssh", ssh_target="user@box-a.example.com")
        s.add(host)
        await s.commit()
    slug, _ = await _seed(host_id=host.id)

    res = await auth_client.patch(
        f"/api/v1/runtimes/db/{slug}", json={"endpoint": "https://other.example.net/v1"}
    )

    assert res.json()["api_key_unbound"] is True


# ── Two writers at once ──────────────────────────────────────────────────────

NEW = "https://other.example.net/v1"


async def _new_secret() -> uuid.UUID:
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        secret = Secret(key=f"k-{uuid.uuid4().hex[:8]}", encrypted_value=encrypt("sk-test-second"))
        s.add(secret)
        await s.commit()
        return secret.id


async def _sent(slug: str) -> dict[str, str]:
    async with AsyncSession(test_engine) as s:
        return await resolve_provider_credentials(s, None, await _row(slug))


def _after_read(monkeypatch, marker: str, then):
    """Runs ``then`` once, right after the first runtime SELECT containing ``marker``."""
    real, state = AsyncSession.exec, {"armed": True}

    async def exec_(self, statement, *args, **kwargs):
        result = await real(self, statement, *args, **kwargs)
        sql = str(statement)
        if state["armed"] and sql.startswith("SELECT runtimes.") and marker in sql:
            state["armed"] = False
            await then()
        return result

    monkeypatch.setattr(AsyncSession, "exec", exec_)
    return state


@pytest.mark.parametrize("other", [
    {},                                                  # a key is saved meanwhile
    {"endpoint": "https://third.example.org/v1"},        # moved elsewhere, with its key
])
async def test_patch_that_committed_after_the_first_read_is_seen(auth_client, monkeypatch, other):
    slug, _ = await _seed(with_key=False)
    key_id = await _new_secret()

    async def meanwhile():
        res = await auth_client.patch(
            f"/api/v1/runtimes/db/{slug}", json={**other, "api_key_secret_id": str(key_id)}
        )
        assert res.status_code == 200, res.text

    state = _after_read(monkeypatch, "runtimes.slug =", meanwhile)
    res = await auth_client.patch(f"/api/v1/runtimes/db/{slug}", json={"endpoint": NEW})

    assert not state["armed"]
    assert res.json()["api_key_unbound"] is True
    assert (await _row(slug)).endpoint == NEW
    assert await _sent(slug) == {}


async def test_key_saved_while_the_boxes_are_probed_is_seen(auth_client, monkeypatch):
    """A duo PATCH naming host_id asks the network first; the longest window."""
    slug, _ = await _seed(with_key=False)
    key_id = await _new_secret()
    probes: list[int] = []

    async def members(*args, **kwargs):
        probes.append(1)
        return [1] if len(probes) == 1 else []

    async def running(*args, **kwargs):
        res = await auth_client.patch(
            f"/api/v1/runtimes/db/{slug}", json={"api_key_secret_id": str(key_id)}
        )
        assert res.status_code == 200, res.text
        return False

    async def no_plan(*args, **kwargs):
        return None

    monkeypatch.setattr(runtimes_router.runtime_membership, "members_of", members)
    monkeypatch.setattr(runtimes_router.runtime_membership, "is_running", running)
    monkeypatch.setattr(runtimes_router, "_plan_duo_membership", no_plan)

    res = await auth_client.patch(
        f"/api/v1/runtimes/db/{slug}", json={"endpoint": NEW, "host_id": None}
    )

    assert res.status_code == 200, res.text
    assert res.json()["api_key_unbound"] is True
    assert await _sent(slug) == {}


async def test_runtime_deleted_after_the_first_read_is_404(auth_client, monkeypatch):
    slug, _ = await _seed()

    async def delete():
        async with AsyncSession(test_engine) as s:
            await s.delete((await s.exec(select(Runtime).where(Runtime.slug == slug))).one())
            await s.commit()

    state = _after_read(monkeypatch, "runtimes.slug =", delete)
    res = await auth_client.patch(f"/api/v1/runtimes/db/{slug}", json={"endpoint": NEW})

    assert not state["armed"]
    assert res.status_code == 404, res.text


async def test_address_and_box_in_one_request_unbinds(auth_client):
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        host = Host(display_name="Box B", slug="box-b", kind="ssh")
        s.add(host)
        await s.commit()
    slug, _ = await _seed()

    res = await auth_client.patch(
        f"/api/v1/runtimes/db/{slug}", json={"endpoint": NEW, "host_id": str(host.id)}
    )

    assert res.status_code == 200, res.text
    assert res.json()["api_key_unbound"] is True
    assert await _sent(slug) == {}


@pytest.mark.postgres
async def test_move_waits_for_a_writer_that_holds_the_row(auth_client):
    slug, _ = await _seed(with_key=False)
    key_id = await _new_secret()
    async with AsyncSession(test_engine) as writer:
        row = (await writer.exec(
            select(Runtime).where(Runtime.slug == slug).with_for_update()
        )).one()
        row.api_key_secret_id = key_id
        writer.add(row)
        await writer.flush()
        move = asyncio.create_task(
            auth_client.patch(f"/api/v1/runtimes/db/{slug}", json={"endpoint": NEW})
        )
        done, _ = await asyncio.wait({move}, timeout=1)
        assert not done
        await writer.commit()

    res = await asyncio.wait_for(move, timeout=10)
    assert res.json()["api_key_unbound"] is True
    assert await _sent(slug) == {}


@pytest.mark.postgres
async def test_key_saved_during_a_move_waits_and_lands_after_it(auth_client, monkeypatch):
    slug, _ = await _seed()
    key_id = await _new_secret()
    second: list[asyncio.Task] = []

    async def while_the_move_holds_the_row():
        second.append(asyncio.create_task(auth_client.patch(
            f"/api/v1/runtimes/db/{slug}", json={"api_key_secret_id": str(key_id)}
        )))
        done, _ = await asyncio.wait({second[0]}, timeout=1)
        assert not done

    _after_read(monkeypatch, "FOR UPDATE", while_the_move_holds_the_row)
    move = await auth_client.patch(f"/api/v1/runtimes/db/{slug}", json={"endpoint": NEW})
    assert second, "the move never locked the row"
    res = await asyncio.wait_for(second[0], timeout=10)

    assert move.json()["api_key_unbound"] is True
    assert res.status_code == 200, res.text
    row = await _row(slug)
    assert (row.endpoint, row.api_key_secret_id) == (NEW, key_id)
