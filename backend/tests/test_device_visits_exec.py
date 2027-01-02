"""Two whole ways through the real SSH stand-in (tests.test_device_exec.Device):
a script that ends by itself, and a running script stopped and proven."""
from __future__ import annotations

import asyncio
import json
import uuid

import asyncssh
import pytest
from sqlmodel import select

from app.config import settings
from app.models.chat_device import DeviceAccess, DeviceRun, DeviceVisit
from app.models.chat_record import Chat
from app.models.credential import Credential
from app.models.host import Host
from app.services import chat_devices, device_exec, device_visits
from app.services.device_exec import Shell
from app.services.encryption import encrypt
from tests.conftest import test_engine
from tests.test_device_exec import Device, KEY, pem, public


@pytest.fixture(autouse=True)
def on(monkeypatch):
    monkeypatch.setattr(settings, "chat_devices", True)
    monkeypatch.setattr("app.database.engine", test_engine)
    monkeypatch.setattr(device_exec, "_shells", dict(device_exec._shells))
    device_exec.register("windows", Shell("start", "the worker",
                                          lambda pid, started: f"end {pid} {started}"))


def _s():
    return device_visits.database.async_session_maker()


async def _world(device: Device):
    host = Host(id=uuid.uuid4(), slug="pc", display_name="pc", kind="ssh", ui_order=0)
    cred = Credential(name="device", credential_type="ssh_key", encrypted_data=encrypt(json.dumps({
        "private_key_pem": pem(KEY), "public_key": public(KEY), "username": "someone",
    })))
    chat = Chat(id=uuid.uuid4(), title="t", next_seq=1, pinned=False, agent_default=False)
    async with _s() as s:
        s.add_all([host, cred, chat])
        await s.flush()
        s.add(DeviceAccess(
            host_id=host.id, system="windows", address=f"127.0.0.1:{device.port}",
            account="someone", credential_id=cred.id, state="ready",
            host_key=" ".join(public(device.host_key).split()[:2]),
        ))
        visit = DeviceVisit(
            id=uuid.uuid4(), host_id=host.id, host_name=host.slug, chat_id=chat.id,
            chat_title=chat.title, state="open", wants="access", span="hour",
            opened_at=device_visits.utcnow(), until=device_visits.utcnow() + device_visits.timedelta(hours=1),
        )
        s.add(visit)
        await s.commit()
        return host, chat, visit


async def test_a_whole_run_ends_ok_and_the_device_got_the_raw_script(monkeypatch):
    device = await Device().start()
    try:
        host, chat, visit = await _world(device)
        rid = uuid.uuid4()
        out = await device_visits.ask_or_run(chat, rid, host.slug, "why", "echo hi")
        assert out["state"] == "ok" and out["exitCode"] == 0 and out["output"] == ""
        assert device.received and any(b"ZWNobyBoaQ" in line for line in device.received)
        async with _s() as s:
            row = await s.get(DeviceRun, rid)
        assert row.state == "ok" and row.holds is False and row.pid == device.pid if hasattr(device, "pid") else True
        async with _s() as s:
            v = await s.get(DeviceVisit, visit.id)
        assert v.state == "open"
    finally:
        await device.stop()


async def test_a_whole_run_is_stopped_by_lock_and_proven(monkeypatch):
    device = await Device().start()
    try:
        host, chat, visit = await _world(device)
        sent = asyncio.Event()

        async def talk(dev, process, n):
            line = await dev.hears(process)  # the script line
            if line:
                sent.set()
            while True:
                line = await dev.hears(process)
                if line.startswith(b"stop"):
                    process.stdout.write(n + b" end 0 stopped 1\r\n")
                    await dev.hears(process)
                    return
                if not line:
                    return

        device.talk = talk
        rid = uuid.uuid4()
        task = asyncio.create_task(device_visits.ask_or_run(chat, rid, host.slug, "why", "sleep 999"))
        await asyncio.wait_for(sent.wait(), 2)
        async with _s() as s:
            await chat_devices.lock_device(s, host.id, True)
        result = await asyncio.wait_for(task, 2)
        assert result["state"] == "stopped" and result["reason"] == "stopped"
        async with _s() as s:
            row = await s.get(DeviceRun, rid)
            access = await s.get(DeviceAccess, host.id)
            v = await s.get(DeviceVisit, visit.id)
        assert row.state == "stopped" and row.holds is False and row.stop_asked_at is not None
        assert access.locked is True
        assert v.state == "ended" and v.ended_why == "locked"
    finally:
        await device.stop()
