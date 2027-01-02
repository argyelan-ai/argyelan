"""ADR-129: the person's device routes and the four place routes.

Red first: the routes and the service parts did not exist when these tests
were written. Tokens are walked from the app itself, not from a hand list.
"""
from __future__ import annotations

import base64
import json
import uuid
from datetime import timedelta
from types import SimpleNamespace

import asyncssh
import pytest
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app import sealed_routes as sr
from app.auth import create_access_token, generate_agent_token
from app.config import settings
from app.models.chat_device import DeviceAccess, DeviceRun, DeviceVisit
from app.models.chat_place import ChatPlace
from app.models.chat_record import Chat
from app.models.credential import Credential
from app.models.host import Host
from app.models.user import User
from app.services import device_exec, device_visits, place_tokens
from app.services.encryption import encrypt
from app.utils import utcnow
from tests.conftest import test_engine
from tests.test_sealed_route_probe import _path_for

pytestmark = pytest.mark.asyncio

KEY = asyncssh.generate_private_key("ssh-ed25519")
OTHER_KEY = asyncssh.generate_private_key("ssh-ed25519")

PERSON_PREFIX = "/api/v1/chat-record/chats/{chat_id}/devices"
PLACE_PREFIX = "/api/v1/chat-record/agent/me/place/devices"


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _app():
    from app.main import app

    return app


@pytest.fixture(autouse=True)
def on(monkeypatch):
    monkeypatch.setattr(settings, "chat_devices", True)
    monkeypatch.setattr("app.database.engine", test_engine)
    from app.routers import chat_devices as router_mod

    router_mod._setup_attempts.clear()


async def _admin() -> tuple[User, dict]:
    user = User(id=uuid.uuid4(), email=f"{uuid.uuid4().hex[:8]}@mc.local", name="A", role="admin", is_active=True)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(user)
        await s.commit()
    return user, {"Authorization": f"Bearer {create_access_token(str(user.id), 'admin')}"}


async def _chat(*, place_id=None, owner=None, deleted=False, **more) -> Chat:
    now = utcnow()
    chat = Chat(
        id=uuid.uuid4(), title="device chat", next_seq=1, pinned=False, agent_default=False,
        owner_user_id=owner.id if owner else None,
        place_id=place_id if place_id is not None else uuid.uuid4(),
        deleted_at=now if deleted else None, **more,
    )
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(chat)
        await s.commit()
    return chat


async def _host(slug: str | None = None, **more) -> Host:
    host = Host(slug=slug or f"pc-{uuid.uuid4().hex[:6]}",
                display_name=f"PC {uuid.uuid4().hex[:4]}", kind="ssh", **more)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(host)
        await s.commit()
        return host


async def _access(host: Host, *, state="ready", locked=False, **more) -> DeviceAccess:
    cred = Credential(
        name=f"Device {host.slug}", credential_type="ssh_key",
        encrypted_data=encrypt(json.dumps({
            "private_key_pem": KEY.export_private_key().decode(),
            "public_key": KEY.export_public_key().decode().strip(), "username": "argyelan",
        })),
    )
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(cred)
        await s.flush()
        access = DeviceAccess(
            host_id=host.id, system="windows", address=more.pop("address", f"{uuid.uuid4().hex[:8]}.example"),
            account="argyelan", credential_id=cred.id, state=state, locked=locked,
            host_key=more.pop("host_key", None)
            or asyncssh.generate_private_key("ssh-ed25519").export_public_key().decode().strip(),
            **more,
        )
        s.add(access)
        await s.commit()
        return access


async def _visit(chat: Chat, host: Host, *, state="asked", **more) -> DeviceVisit:
    now = utcnow()
    fields = {
        "id": uuid.uuid4(), "host_id": host.id, "host_name": host.slug, "chat_id": chat.id,
        "state": state, "created_at": now,
    }
    if state == "asked":
        fields.update(wants="access", why="why", command="dir", asked_at=now,
                      ask_until=now + timedelta(hours=24))
    elif state == "open":
        fields.update(wants="access", span="hour", opened_at=now, until=now + timedelta(hours=1))
    fields.update(more)
    visit = DeviceVisit(**fields)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(visit)
        await s.commit()
        return visit


async def _run(host: Host, visit: DeviceVisit, *, state="running", holds=True, **more) -> DeviceRun:
    now = utcnow()
    row = DeviceRun(
        id=more.pop("id", uuid.uuid4()), visit_id=visit.id, host_id=host.id, limit_s=600,
        state=state, holds=holds, holds_until=now + timedelta(minutes=11), started_at=now,
        **more,
    )
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(row)
        await s.commit()
        return row


async def _place_with_chat() -> SimpleNamespace:
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        place = ChatPlace()
        s.add(place)
        await s.commit()
        chat = Chat(title="place chat", place_id=place.id, next_seq=1, pinned=False, agent_default=False)
        s.add(chat)
        await s.commit()
        raw = await place_tokens.issue(s, place)
    return SimpleNamespace(place=place, chat=chat, raw=raw)


def _bearer(raw: str) -> dict:
    return {"Authorization": f"Bearer {raw}"}


async def _agent_token() -> str:
    from app.models.agent import Agent

    raw, token_hash = generate_agent_token()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(Agent(name=f"A-{uuid.uuid4().hex[:6]}", agent_runtime="cli-bridge", agent_token_hash=token_hash))
        await s.commit()
    return raw


# ── token walk: every route the app has under the two prefixes ─────────────


async def test_person_and_place_routes_refuse_every_other_token_kind(client):
    _, auth = await _admin()
    agent = await _agent_token()
    place = await _place_with_chat()
    chat = await _chat()
    host = await _host()
    await _access(host)

    person = [r for r in sr.walk(_app())
              if r.path.startswith(PERSON_PREFIX) and r.method not in ("WS", "HEAD", "OPTIONS", "ANY")]
    assert {(r.method, r.path) for r in person} == {
        ("PUT", PERSON_PREFIX + "/{device_id}"),
        ("DELETE", PERSON_PREFIX + "/{device_id}"),
        ("POST", PERSON_PREFIX + "/{device_id}/decline"),
    }
    fill = {"chat_id": str(chat.id), "device_id": str(host.id), "run_id": str(uuid.uuid4())}
    for r in person:
        path = _path_for(r.path, fill)
        for raw in (agent, place.raw, None):
            headers = {"Authorization": f"Bearer {raw}"} if raw else {}
            kw = {"headers": headers, "json": {}} if r.method in ("PUT", "POST", "PATCH") else {"headers": headers}
            got = await client.request(r.method, path, **kw)
            assert got.status_code in (401, 403), (r.method, r.path, got.status_code, got.text)
        kw = {"headers": auth, "json": {}} if r.method in ("PUT", "POST", "PATCH") else {"headers": auth}
        got = await client.request(r.method, path, **kw)
        assert got.status_code not in (401, 403), (r.method, r.path, got.status_code, got.text)

    places = [r for r in sr.walk(_app())
              if r.path.startswith(PLACE_PREFIX) and r.method not in ("WS", "HEAD", "OPTIONS", "ANY")]
    assert {(r.method, r.path) for r in places} == {
        ("GET", PLACE_PREFIX),
        ("POST", PLACE_PREFIX + "/run"),
        ("GET", PLACE_PREFIX + "/runs/{run_id}"),
        ("POST", PLACE_PREFIX + "/runs/{run_id}/stop"),
    }
    for r in places:
        path = _path_for(r.path, fill)
        body = {}
        if r.path.endswith("/run"):
            body = {"id": str(uuid.uuid4()), "device": "pc", "why": _b64("w"), "script": _b64("dir")}
        for raw in (agent,):
            kw = {"headers": _bearer(raw), "json": body} if r.method == "POST" else {"headers": _bearer(raw)}
            got = await client.request(r.method, path, **kw)
            assert got.status_code in (401, 403), (r.method, r.path, got.status_code, got.text)
        kw = {"headers": auth, "json": body} if r.method == "POST" else {"headers": auth}
        got = await client.request(r.method, path, **kw)
        assert got.status_code in (401, 403), (r.method, r.path, got.status_code, got.text)
        kw = {"headers": _bearer(place.raw), "json": body} if r.method == "POST" else {"headers": _bearer(place.raw)}
        got = await client.request(r.method, path, **kw)
        assert got.status_code not in (401, 403), (r.method, r.path, got.status_code, got.text)


# ── the person's routes ────────────────────────────────────────────────────


async def test_person_allow_decline_end_answer_visit_and_require_a_visible_chat(client):
    user, auth = await _admin()
    chat = await _chat(owner=user)
    host = await _host()
    await _access(host)
    ask = await _visit(chat, host)

    got = await client.put(f"/api/v1/chat-record/chats/{chat.id}/devices/{host.id}",
                           headers=auth, json={"visit": str(ask.id), "span": "hour", "tz": "UTC"})
    assert got.status_code == 200, got.text
    assert got.json() == {"visit": str(ask.id)}
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        assert (await s.get(DeviceVisit, ask.id)).state == "open"

    got = await client.delete(f"/api/v1/chat-record/chats/{chat.id}/devices/{host.id}", headers=auth)
    assert got.status_code == 200 and got.json() == {"visit": None}
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(DeviceVisit, ask.id)
        assert row.state == "ended" and row.ended_why == "person"

    ask2 = await _visit(chat, host)
    got = await client.post(f"/api/v1/chat-record/chats/{chat.id}/devices/{host.id}/decline",
                            headers=auth, json={"visit": str(ask2.id)})
    assert got.status_code == 200 and got.json() == {"visit": str(ask2.id)}
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        assert (await s.get(DeviceVisit, ask2.id)).state == "declined"

    # Another person's deleted chat is not this person's route; deleted is 404.
    deleted = await _chat(owner=user, deleted=True)
    got = await client.delete(f"/api/v1/chat-record/chats/{deleted.id}/devices/{host.id}", headers=auth)
    assert got.status_code == 404


async def test_person_route_refusals_are_locked_not_ready_and_exact(client):
    user, auth = await _admin()
    chat = await _chat(owner=user)
    host = await _host()
    access = await _access(host, state="waiting")
    ask = await _visit(chat, host)

    got = await client.put(f"/api/v1/chat-record/chats/{chat.id}/devices/{host.id}",
                           headers=auth, json={"visit": str(ask.id), "span": "hour", "tz": "UTC"})
    assert got.status_code == 409 and got.json() == {"detail": {"reason": "not_ready"}}

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(DeviceAccess, host.id)
        row.state, row.locked = "ready", True
        await s.commit()
    got = await client.put(f"/api/v1/chat-record/chats/{chat.id}/devices/{host.id}",
                           headers=auth, json={"visit": str(ask.id), "span": "hour", "tz": "UTC"})
    assert got.status_code == 409 and got.json() == {"detail": {"reason": "locked"}}

    # Wrong shape is the contract's bad_request, never FastAPI's 422 list.
    got = await client.put(f"/api/v1/chat-record/chats/{chat.id}/devices/{host.id}",
                           headers=auth, json={"visit": str(ask.id), "span": "week"})
    assert got.status_code == 422 and got.json() == {"detail": {"reason": "bad_request"}}

    # Another visible person's chat? Admin sees all; a plain viewer is refused.
    viewer = User(id=uuid.uuid4(), email=f"{uuid.uuid4().hex[:8]}@mc.local", name="V", role="viewer",
                  is_active=True)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(viewer)
        await s.commit()
    viewer_auth = {"Authorization": f"Bearer {create_access_token(str(viewer.id), 'viewer')}"}
    got = await client.delete(f"/api/v1/chat-record/chats/{chat.id}/devices/{host.id}", headers=viewer_auth)
    assert got.status_code == 403


# ── the place routes ───────────────────────────────────────────────────────


async def test_place_list_only_ready_devices_with_this_chats_window(client, monkeypatch):
    one = await _place_with_chat()
    two = await _place_with_chat()
    ready = await _host("ready-pc")
    await _access(ready, state="ready")
    waiting = await _host("waiting-pc")
    await _access(waiting, state="waiting")
    hidden = await _host("hidden-pc", devices_hidden=True)
    await _access(hidden, state="ready")
    mine = await _visit(one.chat, ready, state="open")
    await _visit(two.chat, ready, state="open", until=utcnow() + timedelta(hours=9))

    got = await client.get(PLACE_PREFIX, headers=_bearer(one.raw))
    assert got.status_code == 200, got.text
    body = got.json()
    assert [d["name"] for d in body] == ["ready-pc"]
    assert body[0]["state"] == "open" and body[0]["until"] == mine.until.isoformat(timespec="microseconds")


async def test_place_run_decodes_base64_and_returns_the_run_shape(client, monkeypatch):
    one = await _place_with_chat()
    host = await _host("win-pc")
    await _access(host)
    await _visit(one.chat, host, state="open")
    seen = []

    async def fake_run(target, script, limit_s, *, started, stop):
        seen.append(script)
        await started(12, 34)
        return device_exec.Ended("done", 0, "hello <redacted>", False, 1)

    monkeypatch.setattr(device_exec, "run", fake_run)
    rid = uuid.uuid4()
    body = {"id": str(rid), "device": "win-pc", "why": _b64("résumé"), "script": _b64("Get-Date")}
    got = await client.post(PLACE_PREFIX + "/run", headers=_bearer(one.raw), json=body)
    assert got.status_code == 200, got.text
    doc = got.json()
    assert set(doc) == {"id", "device", "state", "reason", "exitCode", "seconds", "output", "cut", "masked"}
    assert doc["id"] == str(rid) and doc["device"] == "win-pc" and doc["state"] == "ok"
    assert doc["exitCode"] == 0 and doc["output"] == "hello <redacted>" and doc["masked"] == 1
    assert seen == ["Get-Date"]
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(DeviceRun, rid)
        visit = await s.get(DeviceVisit, row.visit_id)
    assert row.command and "Get-Date" in row.command and "R2V0LURhdGU=" not in row.command
    assert visit.chat_id == one.chat.id


async def test_place_run_refusals_have_exact_bodies(client, monkeypatch):
    one = await _place_with_chat()
    host = await _host("win-pc")
    access = await _access(host)
    await _visit(one.chat, host, state="open")

    def post(doc):
        return client.post(PLACE_PREFIX + "/run", headers=_bearer(one.raw), json=doc)

    bad = await post({"id": str(uuid.uuid4()), "device": "win-pc", "why": _b64("w")})
    assert bad.status_code == 422 and bad.json() == {"detail": {"reason": "bad_request"}}
    extra = await post({"id": str(uuid.uuid4()), "device": "win-pc", "why": _b64("w"),
                        "script": _b64("s"), "x": 1})
    assert extra.status_code == 422 and extra.json() == {"detail": {"reason": "bad_request"}}
    too = await post({"id": str(uuid.uuid4()), "device": "win-pc", "why": _b64("w" * 201),
                      "script": _b64("s")})
    assert too.status_code == 422 and too.json() == {"detail": {"reason": "too_long"}}
    mask = await post({"id": str(uuid.uuid4()), "device": "win-pc", "why": _b64("w"),
                       "script": _b64("Write-Output <redacted>")})
    assert mask.status_code == 422 and mask.json() == {"detail": {"reason": "has_redaction"}}
    unknown = await post({"id": str(uuid.uuid4()), "device": "nope", "why": _b64("w"),
                          "script": _b64("s")})
    assert unknown.status_code == 404 and unknown.json() == {"detail": {"reason": "device_unknown"}}

    access.state = "waiting"
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(access)
        await s.commit()
    not_ready = await post({"id": str(uuid.uuid4()), "device": "win-pc", "why": _b64("w"),
                            "script": _b64("s")})
    assert not_ready.status_code == 409 and not_ready.json() == {"detail": {"reason": "not_ready"}}

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(DeviceAccess, host.id)
        row.state, row.locked = "ready", True
        await s.commit()

    async def off(target, script, limit_s, *, started, stop):
        raise device_exec.Unreachable("off")

    monkeypatch.setattr(device_exec, "run", off)
    # locked comes before running
    locked = await post({"id": str(uuid.uuid4()), "device": "win-pc", "why": _b64("w"),
                         "script": _b64("s")})
    assert locked.status_code == 409 and locked.json() == {"detail": {"reason": "locked"}}
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(DeviceAccess, host.id)
        row.locked = False
        await s.commit()
    unreachable = await post({"id": str(uuid.uuid4()), "device": "win-pc", "why": _b64("w"),
                              "script": _b64("s")})
    assert unreachable.status_code == 503
    assert unreachable.json() == {"detail": {"reason": "unreachable", "why": "off"}}


async def test_place_read_and_stop_of_another_chats_run_are_run_unknown(client):
    one, two = await _place_with_chat(), await _place_with_chat()
    host = await _host("win-pc")
    await _access(host)
    window = await _visit(two.chat, host, state="open")
    row = await _run(host, window, state="running")

    got = await client.get(PLACE_PREFIX + f"/runs/{row.id}", headers=_bearer(one.raw))
    assert got.status_code == 404 and got.json() == {"detail": {"reason": "run_unknown"}}
    got = await client.post(PLACE_PREFIX + f"/runs/{row.id}/stop", headers=_bearer(one.raw))
    assert got.status_code == 404 and got.json() == {"detail": {"reason": "run_unknown"}}
    own = await client.get(PLACE_PREFIX + f"/runs/{row.id}", headers=_bearer(two.raw))
    assert own.status_code == 202 and own.json()["state"] == "running"


async def test_place_stop_sets_the_wish_wakes_the_task_and_records_stopped(client, monkeypatch):
    import asyncio

    one = await _place_with_chat()
    host = await _host("win-pc")
    await _access(host)
    window = await _visit(one.chat, host, state="open")
    monkeypatch.setattr(device_visits, "END_WAIT_S", 0.05)
    stopped, runs = asyncio.Event(), asyncio.Event()

    async def fake_run(target, script, limit_s, *, started, stop):
        await started(12, 34)
        runs.set()
        await stop.wait()
        stopped.set()
        return device_exec.Ended("stopped")

    monkeypatch.setattr(device_exec, "run", fake_run)
    rid = uuid.uuid4()
    task = asyncio.create_task(device_visits.ask_or_run(one.chat.id, rid, host.slug, "w", "dir"))
    await asyncio.wait_for(runs.wait(), 5)  # the run knows its process: SQLite has one connection for both sides
    await asyncio.sleep(0.1)
    got = await client.post(PLACE_PREFIX + f"/runs/{rid}/stop", headers=_bearer(one.raw))
    assert got.status_code == 200, got.text
    assert got.json()["state"] == "stopped" and got.json()["reason"] == "stopped"
    assert stopped.is_set()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        current = await s.get(DeviceRun, rid)
    assert current.stop_asked_at is not None and current.holds is False
    await task


# ── GET /api/v1/devices: ending and registry address ────────────────────────


async def test_devices_list_shows_ending_and_the_registry_address(client):
    _, auth = await _admin()
    host = await _host("pc")
    await _access(host)
    other = await _host("pc2")
    await _access(other)
    # An open window of a chat: ending stays null even while a command runs.
    chat1 = await _chat()
    window = await _visit(chat1, host, state="open")
    await _run(host, window, state="running", holds=True)
    # An ended window whose command still holds the device: ending says how.
    chat2 = await _chat()
    ended = await _visit(chat2, other, state="ended", ended_at=utcnow(), ended_why="person")
    await _run(other, ended, state="unknown", holds=True)
    # A host without access reports the registry's address.
    bare = await _host("bare", ssh_host="203.0.113.7")

    got = await client.get("/api/v1/devices", headers=auth)
    assert got.status_code == 200, got.text
    by_slug = {d["slug"]: d for d in got.json()}
    ends = {v["id"]: v["ending"] for v in by_slug["pc"]["openVisits"]}
    ends |= {v["id"]: v["ending"] for v in by_slug["pc2"]["openVisits"]}
    assert ends[str(window.id)] is None
    assert ends[str(ended.id)] == "unsure"
    assert by_slug["bare"]["setup"] == "none" and by_slug["bare"]["address"] == "203.0.113.7"


async def test_check_with_unreachable_new_address_keeps_the_old_one(client, monkeypatch):
    _, auth = await _admin()
    host = await _host("pc")
    await _access(host, address="203.0.113.9")

    async def off(target):
        raise device_exec.Unreachable("off")

    monkeypatch.setattr(device_exec, "check", off)
    got = await client.post(f"/api/v1/devices/{host.id}/check", headers=auth,
                            json={"address": "203.0.113.10"})
    assert got.status_code == 200
    assert got.json()["address"] == "203.0.113.9"
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        assert (await s.get(DeviceAccess, host.id)).address == "203.0.113.9"


async def test_place_stop_falls_back_to_device_exec_end(client, monkeypatch):
    one = await _place_with_chat()
    host = await _host("win-pc")
    await _access(host)
    window = await _visit(one.chat, host, state="open")
    row = await _run(host, window, state="running", pid=1234, pid_started=5678)
    called = []

    async def ends(target, pid, pid_started):
        called.append((pid, pid_started))
        return True

    monkeypatch.setattr(device_exec, "end", ends)
    got = await client.post(PLACE_PREFIX + f"/runs/{row.id}/stop", headers=_bearer(one.raw))
    assert got.status_code == 200, got.text
    assert got.json()["state"] == "stopped" and got.json()["reason"] == "stopped"
    assert called == [(1234, 5678)]


async def test_place_run_refuses_a_body_over_16_kb_before_parsing(client, monkeypatch):
    one = await _place_with_chat()
    from app.routers import chat_record

    called = []

    def form(raw):
        called.append(raw)
        raise AssertionError("body parsed after the 16 KB limit")

    monkeypatch.setattr(chat_record, "_device_run_form", form)
    got = await client.post(PLACE_PREFIX + "/run", headers=_bearer(one.raw),
                            content=b"x" * (16 * 1024 + 1),
                            params=None)
    assert got.status_code == 422 and got.json() == {"detail": {"reason": "bad_request"}}
    assert called == []


async def test_place_stop_releases_the_request_session_before_the_wait(client, monkeypatch):
    one = await _place_with_chat()
    from app.routers import chat_record

    seen = {}
    original_release = chat_record.release_session

    async def release(session, *, route="?"):
        seen["released"] = True
        await original_release(session, route=route)

    async def stop_run(chat, run_id):
        seen["before_stop"] = seen.get("released", False)
        return {"id": run_id, "device": "pc", "state": "stopped", "reason": "stopped",
                "exitCode": None, "seconds": 1, "output": "", "cut": False, "masked": 0}

    monkeypatch.setattr(chat_record, "release_session", release)
    monkeypatch.setattr(device_visits, "stop_run", stop_run)
    got = await client.post(PLACE_PREFIX + f"/runs/{uuid.uuid4()}/stop", headers=_bearer(one.raw))
    assert got.status_code == 200
    assert seen.get("before_stop") is True
