"""services/device_exec.py against an SSH server inside the test.

The server is a real asyncssh server that speaks the lines of the protocol by
script, so every order of events can be forced instead of waited for. What only
a real device can show (that nothing lives on) is in
``test_device_exec_container.py``.
"""
from __future__ import annotations

import asyncio
import base64
import dataclasses
import json
import logging
import threading
import uuid
from pathlib import Path

import asyncssh
import pytest
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.config import settings
from app.models.credential import Credential
from app.models.host import Host
from app.services import device_exec
from app.services.device_exec import Ended, NoKey, Shell, Target, Unreachable
from app.services.encryption import encrypt
from tests.conftest import test_engine
from tests.device_linux.relay import Relay

KEY, OTHER_KEY = (asyncssh.generate_private_key("ssh-ed25519") for _ in range(2))
PID, PID_STARTED = 4711, 639029318301234567


def pem(key: asyncssh.SSHKey) -> str:
    return key.export_private_key().decode()


def public(key: asyncssh.SSHKey) -> str:
    return key.export_public_key().decode().strip()


class Device:
    """One SSH server. ``talk(device, process, n)`` is what its starter does after the pid line."""

    def __init__(self) -> None:
        self.host_key = asyncssh.generate_private_key("ssh-ed25519")
        self.fits = [public(KEY)]
        self.connections = 0
        self.offered: list[str] = []
        self.accounts: list[str] = []
        self.passwords: list[str] = []
        self.commands: list[str] = []
        self.n = ""
        self.limit = ""
        self.received: list[bytes] = []  # lines after the first one
        self.gone = asyncio.Event()  # a starter saw its input end
        self.open = []
        self.before_pid = b""
        self.says_pid = True
        self.talk = Device.runs()

    @staticmethod
    def runs(output: bytes = b"", end: str = "0 done 1"):
        async def talk(device: Device, process, n: bytes) -> None:
            if await device.hears(process):
                process.stdout.write(output + b"\r\n" + n + b" end " + end.encode() + b"\r\n")
                await device.hears(process)  # like Windows: the channel stays open after the end

        return talk

    async def hears(self, process) -> bytes:
        try:
            line = await process.stdin.readline()
        except (asyncssh.Error, OSError):
            line = b""
        if line:
            self.received.append(line)
        else:
            self.gone.set()
        return line

    async def start(self) -> Device:
        device = self

        class Server(asyncssh.SSHServer):
            def connection_made(self, conn):
                device.connections += 1
                device.open.append(conn)

            def begin_auth(self, username):
                device.accounts.append(username)
                return True

            def password_auth_supported(self):
                return True

            def validate_password(self, username, password):
                device.passwords.append(password)
                return True

            def public_key_auth_supported(self):
                return True

            def validate_public_key(self, username, key):
                device.offered.append(public(key))
                return public(key) in device.fits

        async def handle(process):
            device.commands.append(process.command)
            first = await process.stdin.readline()
            if first:
                device.n, device.limit = first.decode().split()
                n = first.split()[0]
                process.stdout.write(device.before_pid)
                if device.says_pid:
                    process.stdout.write(b"%s pid %d %d\r\n" % (n, PID, PID_STARTED))
                    await device.talk(device, process, n)
                else:
                    await device.hears(process)
            process.exit(0)

        self.server = await asyncssh.create_server(
            Server, "127.0.0.1", 0, server_host_keys=[self.host_key], process_factory=handle, encoding=None,
        )
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def stop(self) -> None:
        for conn in self.open:
            conn.abort()
        self.server.close()
        await asyncio.wait_for(self.server.wait_closed(), 30)


@pytest.fixture(autouse=True)
async def hosts_stay_as_they_are(monkeypatch):
    """A registered box on the same address without a key: nothing here may teach it one."""
    monkeypatch.setattr("app.database.engine", test_engine)

    async def rows():
        async with AsyncSession(test_engine) as s:
            return [h.model_dump() for h in (await s.exec(select(Host))).all()]

    async with AsyncSession(test_engine) as s:
        s.add(Host(slug="box", display_name="Box", kind="ssh", ssh_host="127.0.0.1", ssh_user="mc"))
        await s.commit()
    before = await rows()
    yield
    assert await rows() == before and len(before) == 1


@pytest.fixture(autouse=True)
def test_shell(monkeypatch):
    monkeypatch.setattr(device_exec, "_shells", dict(device_exec._shells))
    device_exec.register("test", Shell("start", "the worker", lambda pid, started: f"end {pid} {started}"))


@pytest.fixture
async def device():
    device = await Device().start()
    yield device
    await device.stop()


async def credential(private_key: str) -> uuid.UUID:
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = Credential(name="device", credential_type="ssh_key",
                         encrypted_data=encrypt(json.dumps({"private_key_pem": private_key})))
        s.add(row)
        await s.commit()
        return row.id


async def target_of(device: Device, **other) -> Target:
    return Target(**{
        "system": "test", "address": "127.0.0.1", "account": "weak", "port": device.port,
        "host_key": public(device.host_key), "credential_id": other.pop("credential_id", None) or await credential(pem(KEY)),
        **other,
    })


async def yes(_pid, _pid_started) -> bool:
    return True


async def go(device: Device, script: str = "whoami", limit: int = 60, started=yes, stop=None, **other) -> Ended:
    return await device_exec.run(
        await target_of(device, **other), script, limit, started=started, stop=stop or asyncio.Event())


# ── a run from begin to end ──────────────────────────────────────────────────


async def test_a_run_says_its_lines_in_order(device):
    device.before_pid = b"a banner of the shell\r\n"
    device.talk = Device.runs("Grüße 🦊\r\n".encode(), "7 done 1")  # lang-de-ok
    told = []

    async def started(pid, pid_started):
        told.append((pid, pid_started, list(device.received)))
        return True

    ended = await go(device, 'echo "Grüße"', limit=42, started=started)  # lang-de-ok

    assert ended == Ended("done", 7, "Grüße 🦊\r\n", False, 0)  # lang-de-ok
    assert told == [(PID, PID_STARTED, [])]
    assert device.commands == ["start"] and device.limit == "42"
    assert len(device.n) == 16 and int(device.n, 16) >= 0
    work, script, size = device.received[0].split(b" ")
    assert size == b"%d.\n" % len(work + b" " + script)  # a line that was cut off has no such end
    assert base64.b64decode(work).decode("utf-16-le") == "the worker"
    assert base64.b64decode(script).decode() == 'echo "Grüße"'  # lang-de-ok


async def test_masking_gets_64_kb_at_most_and_not_on_the_event_loop(device, monkeypatch):
    seen = []

    def mask(text):
        seen.append((threading.get_ident(), len(text)))
        return text

    monkeypatch.setattr(device_exec, "mask_text", mask)
    for size in (64 * 1024, 300_000):
        device.talk = Device.runs(b"x" * size)
        await go(device)
    assert [n for _, n in seen] == [64 * 1024, 16 * 1024, 48 * 1024]
    assert threading.get_ident() not in {thread for thread, _ in seen}


async def test_every_run_has_a_new_word(device):
    await go(device)
    first = device.n
    await go(device)
    assert device.n != first


@pytest.mark.parametrize("end, word", [
    ("124 stopped 3", "stopped"), ("124 time_limit 3", "time_limit"), ("124 not_ended 3", "not_ended"),
    ("70 no_job 0", "no_job"),
])
async def test_only_done_has_an_exit_code(device, end, word):
    device.talk = Device.runs(b"half", end)
    assert await go(device) == Ended(word, None, "half", False, 0)


async def test_an_error_channel_full_of_text_does_not_block(device):
    async def talk(device, process, n):
        await device.hears(process)
        process.stderr.write(b"x" * (6 * 1024 * 1024))  # more than the window of a channel
        await process.stderr.drain()
        process.stdout.write(b"\n" + n + b" end 0 done 1\n")

    device.talk = talk
    assert (await go(device)).word == "done"


async def test_a_made_up_end_line_is_output(device):
    lines = b"0123456789abcdef end 0 stopped 0\r\nend 0 done 1"
    device.talk = Device.runs(lines, "3 done 1")
    assert await go(device) == Ended("done", 3, lines.decode(), False, 0)


@pytest.mark.parametrize("script, limit", [("x" * 5601, 60), ("ü" * 2801, 60), ("", 60), ("x", 0), ("x", 601), ("x", True)])  # lang-de-ok
async def test_outside_of_the_limits_nothing_is_opened(device, script, limit):
    with pytest.raises(ValueError) as caught:
        await go(device, script, limit)
    assert len(script) < 2 or script not in str(caught.value)
    assert device.connections == 0


async def test_the_limits_themselves_are_fine(device):
    assert (await go(device, "ü" * 2800, 600)).word == "done"  # lang-de-ok


# ── stop, and the moment between number and script ───────────────────────────


@pytest.mark.parametrize("answer, stops", [(False, False), (None, False), (True, True)])
async def test_between_number_and_script_nothing_is_sent(device, answer, stops):
    stop = asyncio.Event()

    async def started(_pid, _pid_started):
        # A whole second connection: a script sent too early would have arrived by now.
        await device_exec.check(await target_of(device))
        if stops:
            stop.set()  # the very last moment: no look at the clock between this and the send
        return answer

    assert await go(device, started=started, stop=stop) == Ended("not_sent")
    await asyncio.wait_for(device.gone.wait(), 30)
    assert device.received == []


async def test_stop_while_the_number_is_being_stored_lets_it_be_stored(device):
    stop, stored = asyncio.Event(), []

    async def started(pid, _pid_started):
        stop.set()
        await asyncio.wait_for(device.gone.wait(), 30)  # the device is let go meanwhile
        stored.append(pid)
        return True

    assert await go(device, started=started, stop=stop) == Ended("not_sent")
    assert stored == [PID] and device.received == []


async def test_stop_before_the_number_and_before_the_connection(device):
    stop = asyncio.Event()
    stop.set()
    assert await go(device, stop=stop) == Ended("not_sent")
    assert device.connections == 0

    stop = asyncio.Event()
    device.says_pid = False
    running = asyncio.create_task(go(device, stop=stop))
    while not device.n:
        await asyncio.sleep(0.01)
    stop.set()
    assert await running == Ended("not_sent")


async def test_stop_right_after_the_script_follows_it_as_a_line(device):
    stop = asyncio.Event()

    async def started(_pid, _pid_started):
        asyncio.get_running_loop().call_soon(stop.set)
        return True

    async def talk(device, process, n):
        await device.hears(process)
        assert await device.hears(process) == b"stop\n"
        process.stdout.write(b"\r\n" + n + b" end 124 stopped 2\r\n")

    device.talk = talk
    assert (await go(device, started=started, stop=stop)).word == "stopped"
    assert len(device.received) == 2


async def test_when_the_number_cannot_be_stored_the_error_is_told_and_nothing_sent(device):
    async def started(_pid, _pid_started):
        raise ConnectionError("database away")

    with pytest.raises(ConnectionError, match="database away"):
        await go(device, started=started)
    await asyncio.wait_for(device.gone.wait(), 30)
    assert device.received == []


async def test_a_starter_that_waited_too_long_ran_nothing(device):
    async def talk(device, process, n):
        process.stdout.write(n + b" end 75 no_script\r\n")
        await device.hears(process)

    device.talk = talk
    assert await go(device) == Ended("not_sent")


async def test_the_end_line_of_a_starter_without_a_count_is_understood(device):
    """`75 no_script` and `70 no_job` come without the number of processes left."""
    for code, word in (("75 no_script", "not_sent"), ("70 no_job", "no_job")):
        device.talk = Device.runs(b"", code)
        assert (await go(device)).word == word


# ── no end line ──────────────────────────────────────────────────────────────


async def test_a_lost_connection_is_told_as_lost(device):
    async def talk(device, process, n):
        await device.hears(process)
        process.stdout.write(b"so far")
        await process.stdout.drain()
        device.open[-1].close()

    device.talk = talk
    assert await go(device) == Ended("connection_lost", None, "so far", False, 0)


async def test_a_closed_channel_without_an_end_line_is_lost_too(device):
    async def talk(device, process, n):
        await device.hears(process)
        process.stdout.write(n + b" end 0 do")  # cut in the middle of the word

    device.talk = talk
    assert (await go(device)).word == "connection_lost"


async def test_lost_before_the_script_means_not_sent(device):
    device.says_pid = False

    async def hears(process):
        device.open[-1].close()
        return b""

    device.hears = hears
    assert await go(device) == Ended("not_sent")


async def test_a_device_that_says_nothing_does_not_hold_us(device, monkeypatch):
    monkeypatch.setattr(device_exec, "PID_S", 0.2)
    device.says_pid = False
    assert await go(device) == Ended("not_sent")


@pytest.mark.parametrize("limit, stops", [(1, False), (600, True)])
async def test_a_starter_that_never_ends_is_given_up(device, monkeypatch, limit, stops):
    """Past the limit, and after a stop, the starter gets GRACE_S to say its end."""
    monkeypatch.setattr(device_exec, "GRACE_S", 0.2)
    stop = asyncio.Event()

    async def started(_pid, _pid_started):
        if stops:
            asyncio.get_running_loop().call_soon(stop.set)
        return True

    async def talk(device, process, n):
        while await device.hears(process):
            pass

    device.talk = talk
    assert (await go(device, limit=limit, started=started, stop=stop)).word == "connection_lost"
    await asyncio.wait_for(device.gone.wait(), 30)  # and the device sees us leave


async def test_cancelling_the_call_lets_the_device_go(device):
    async def talk(device, process, n):
        await device.hears(process)
        running.cancel()
        await device.hears(process)

    device.talk = talk
    running = asyncio.create_task(go(device))
    with pytest.raises(asyncio.CancelledError):
        await running
    await asyncio.wait_for(device.gone.wait(), 30)


# ── who gets in ──────────────────────────────────────────────────────────────


@pytest.fixture
async def other_ways_in(monkeypatch, tmp_path):
    """A general key that fits, in every place such a key can lie; plus an agent."""
    (tmp_path / ".ssh").mkdir()
    for path in (tmp_path / "general", tmp_path / ".ssh" / "id_ed25519"):
        path.write_text(pem(KEY))
        path.chmod(0o600)
    (tmp_path / ".ssh" / "config").write_text(f"Host *\n  IdentityFile {tmp_path}/general\n")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(settings, "dgx_ssh_key_path", str(tmp_path / "general"))
    asked = []
    here = f"/tmp/argt-{uuid.uuid4().hex[:8]}"  # a socket path has to be short

    async def agent(_reader, writer):
        asked.append(1)
        writer.close()

    server = await asyncio.start_unix_server(agent, here)
    monkeypatch.setenv("SSH_AUTH_SOCK", here)
    yield asked
    server.close()
    Path(here).unlink(missing_ok=True)


@pytest.mark.parametrize("what", ["missing", "garbage", "encrypted", "empty"])
async def test_without_its_own_key_no_connection_is_opened(device, other_ways_in, what):
    which = {
        "missing": uuid.uuid4,
        "garbage": lambda: credential("-----BEGIN KEY-----\nabc\n-----END KEY-----\n"),
        "encrypted": lambda: credential(KEY.export_private_key(passphrase="geheim").decode()),  # lang-de-ok
        "empty": lambda: credential(""),
    }[what]()
    target = await target_of(device, credential_id=which if isinstance(which, uuid.UUID) else await which)
    with pytest.raises(NoKey):
        await device_exec.run(target, "whoami", 60, started=yes, stop=asyncio.Event())
    with pytest.raises(NoKey):
        await device_exec.check(target)
    assert await device_exec.end(target, PID, PID_STARTED) is False
    assert device.connections == 0 and other_ways_in == []


async def test_a_key_that_is_refused_is_the_only_one_offered(device, other_ways_in):
    target = await target_of(device, credential_id=await credential(pem(OTHER_KEY)))
    with pytest.raises(Unreachable) as caught:
        await device_exec.check(target)
    assert caught.value.why == "refused"
    assert set(device.offered) == {public(OTHER_KEY)}
    assert device.passwords == [] and other_ways_in == [] and device.commands == []


async def test_account_and_address_are_the_targets_whatever_the_ssh_config_says(device, other_ways_in, tmp_path):
    made = tmp_path / "proxy-ran"
    (tmp_path / ".ssh" / "config").write_text(
        f"Host *\n  User somebody\n  HostName 192.0.2.1\n  Port 1\n  ProxyCommand touch {made}\n")
    assert (await go(device, account="the-weak-one")).word == "done"
    assert set(device.accounts) == {"the-weak-one"}
    assert not made.exists()


async def test_end_believes_no_other_device(device):
    """Whoever answers there with another key: its words are not even asked for."""
    target = await target_of(device, host_key=public(OTHER_KEY))
    assert await device_exec.end(target, PID, PID_STARTED) is False
    assert device.offered == [] and device.commands == []


async def test_a_network_that_falls_silent_is_noticed(device, monkeypatch):
    monkeypatch.setattr(device_exec, "KEEPALIVE_S", 0.1)

    async def talk(device, process, n):
        while await device.hears(process):
            pass

    device.talk = talk
    async with Relay(device.port) as relay:

        async def started(_pid, _pid_started):
            asyncio.get_running_loop().call_later(0.2, relay.silence)
            return True

        ended = await asyncio.wait_for(go(device, limit=600, started=started, port=relay.port), 60)
    assert ended.word == "connection_lost"


@pytest.mark.parametrize("bad", [
    {"address": "x" * 300}, {"address": "a..b"}, {"address": "a\0b"}, {"port": 70_000}, {"port": -1},
    {"account": "a\u0007b"},
])
async def test_an_address_nobody_can_use_is_an_error_of_ours(device, bad):
    target = await target_of(device, **bad)
    with pytest.raises(Unreachable) as caught:
        await device_exec.check(target)
    assert caught.value.why == "off"
    assert await device_exec.end(target, PID, PID_STARTED) is False


@pytest.mark.parametrize("line", ["", "   ", "ssh-ed25519 nonsense"])
async def test_without_a_host_key_no_connection_is_opened(device, line):
    with pytest.raises(NoKey):
        await go(device, host_key=line)
    assert device.connections == 0


@pytest.mark.parametrize("kind", ["ssh-ed25519", "ecdsa-sha2-nistp256"])
async def test_another_host_key_ends_it_before_any_credential(device, kind):
    with pytest.raises(Unreachable) as caught:
        await go(device, host_key=public(asyncssh.generate_private_key(kind)))
    assert caught.value.why == "changed"
    assert device.offered == [] and device.commands == []


async def test_a_shut_port_is_closed(device):
    target = await target_of(device)
    await device_exec.check(target)
    await device.stop()
    with pytest.raises(Unreachable) as caught:
        await device_exec.check(target)
    assert caught.value.why == "closed"
    assert await device_exec.end(target, PID, PID_STARTED) is False


@pytest.mark.parametrize("says", [b"HTTP/1.1 400 Bad Request\r\n\r\n", b""])
async def test_something_that_does_not_speak_ssh_is_closed(says, monkeypatch):
    monkeypatch.setattr(device_exec, "CONNECT_S", 1 if not says else 30)
    writers = []

    async def other(_reader, writer):
        writers.append(writer)
        writer.write(says)
        if says:
            writer.close()

    server = await asyncio.start_server(other, "127.0.0.1", 0)
    target = Target("test", "127.0.0.1", "weak", public(KEY), await credential(pem(KEY)),
                    server.sockets[0].getsockname()[1])
    with pytest.raises(Unreachable) as caught:
        await device_exec.check(target)
    assert caught.value.why == "closed"
    for writer in writers:
        writer.close()
    server.close()


@pytest.mark.parametrize("address", ["192.0.2.1", "no-such-device.invalid", ""])
async def test_no_answer_is_off(address, monkeypatch):
    assert device_exec.CONNECT_S == 10
    monkeypatch.setattr(device_exec, "CONNECT_S", 1)
    target = Target("test", address, "weak", public(KEY), await credential(pem(KEY)))
    with pytest.raises(Unreachable) as caught:
        await device_exec.check(target)
    assert caught.value.why == "off"


# ── end() ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("word, nothing_runs", [
    ("gone", True), ("other", True), ("ended", True), ("not ended", False), ("unsure", False), ("", False),
    ("it ended", False),
])
async def test_end_believes_only_the_known_words(device, monkeypatch, word, nothing_runs):
    async def start_process(process):
        device.commands.append(process.command)
        process.stdout.write(f"{word}\r\n".encode())
        process.exit(0)

    await device.stop()
    server = await asyncssh.create_server(
        asyncssh.SSHServer, "127.0.0.1", device.port, server_host_keys=[device.host_key],
        authorized_client_keys=asyncssh.import_authorized_keys(public(KEY)),
        process_factory=start_process, encoding=None)
    try:
        assert await device_exec.end(await target_of(device), PID, PID_STARTED) is nothing_runs
        assert device.commands == [f"end {PID} {PID_STARTED}"]
    finally:
        server.close()


@pytest.mark.parametrize("pid, started", [("1;evil", 1), (1, "1;evil"), (0, 1), (-1, 1), (2**31, 1), (True, 1), (1, 2**63)])
async def test_end_takes_numbers_only(device, pid, started):
    with pytest.raises(ValueError):
        await device_exec.end(await target_of(device), pid, started)
    assert device.connections == 0


# ── nothing secret in a log or an error ──────────────────────────────────────


async def test_nothing_of_script_output_word_or_key_is_logged(device, caplog):
    caplog.set_level(logging.DEBUG)
    script, output = "echo script-words-7c1", b"output-words-9d2"

    async def lost(device, process, n):
        await device.hears(process)
        process.stdout.write(output)
        await process.stdout.drain()
        device.open[-1].abort()

    for talk in (Device.runs(output), lost):
        device.talk = talk
        await go(device, script)
    assert "run on a device (loopback address): done after" in caplog.text

    errors = []
    device.fits = []
    for other in ({}, {"host_key": public(OTHER_KEY)}, {"credential_id": uuid.uuid4()}):
        with pytest.raises((Unreachable, NoKey)) as caught:
            await go(device, script, **other)
        errors += [str(caught.value), repr(caught.value.__cause__), repr(caught.value.__context__)]

    told = caplog.text + "".join(errors)
    secret = ["script-words", "output-words", device.n, base64.b64encode(script.encode()).decode(),
              *pem(KEY).splitlines()[1:-1]]
    assert all(secret) and not [s for s in secret if s in told]
    assert "127.0.0.1" not in "".join(errors)


async def test_asyncssh_does_not_log_who_and_where(caplog):
    caplog.set_level(logging.DEBUG)
    token = device_exec._ours.set(True)  # the server of this test logs through the same logger: keep it out
    device = await Device().start()
    device_exec._ours.reset(token)
    try:
        target = await target_of(device, account="the-weak-account")
        await device_exec.check(target)
        await device_exec.run(target, "whoami", 60, started=yes, stop=asyncio.Event())
        device.fits = []
        for call in (device_exec.check(target), device_exec.check(dataclasses.replace(target, host_key=public(KEY)))):
            with pytest.raises(Unreachable):
                await call
        assert await device_exec.end(target, PID, PID_STARTED) is False
        ours = [r.getMessage() for r in caplog.records]
        assert ours and not [m for m in ours if "the-weak-account" in m or "127.0.0.1" in m or "start" in m]
        # Everybody else's connections log as before.
        logging.getLogger("asyncssh").info("somebody else's line")
        assert "somebody else's line" in caplog.text
    finally:
        await device.stop()


# ── the output ───────────────────────────────────────────────────────────────

N = b"00112233445566aa"
END = b"\r\n" + N + b" end 0 done 1\r\n"
TOKEN = "ghp_" + "a1B2c3D4e5" * 4


def told(data: bytes, size: int = 64 * 1024):
    out, end = device_exec._Output(N), None
    for i in range(0, len(data), size):
        end = out.feed(data[i:i + size])
        if end:
            break
    return end, out.told()


def test_an_end_line_split_anywhere_is_found_and_is_not_output():
    data = b"last words" + END
    for i in range(len(data) + 1):
        out = device_exec._Output(N)
        end = out.feed(data[:i]) or out.feed(data[i:])
        assert (end, out.told()) == (("done", 0), ("last words", False, 0)), i
    assert told(data, 1) == (("done", 0), ("last words", False, 0))


@pytest.mark.parametrize("output", [b"", b"no break", b"one\r\n", b"two\r\n\r\n", b"unix\n"])
def test_exactly_one_line_break_belongs_to_the_end_line(output):
    assert told(output + END)[1][0] == output.decode()


def test_invalid_utf8_becomes_the_replacement_sign():
    assert told(b"a\xff\xc3" + END)[1][0] == "a��"


def test_up_to_16_kb_are_whole_and_one_more_is_cut():
    whole = b"x" * (16 * 1024)
    assert told(whole + END)[1] == (whole.decode(), False, 0)
    text, cut, _ = told(b"a" * 4096 + b"GAP" + b"z" * 12288 + END)[1]
    assert cut and text == "a" * 4096 + "\n" + "z" * 12288


def test_of_a_long_output_the_first_and_the_last_lines_are_kept():
    text, cut, masked = told(b"first\n" + b"some line\n" * 100_000 + b"last words" + END)[1]
    assert cut and masked == 0
    assert text.startswith("first\n") and text.endswith("\nlast words")
    assert sum(line != "some line" for line in text.splitlines()) <= 4  # first, last, and one at each cut
    assert 15 * 1024 < len(text) <= 16 * 1024 + 1


@pytest.mark.parametrize("tail", [b"", b"\r\n"])
def test_of_one_endless_line_the_end_is_still_there(tail):
    text, cut, _ = told(b"begin " + b"x" * 1_000_000 + b" last words" + tail + END)[1]
    assert cut and text.startswith("begin x") and text.rstrip().endswith("x last words")


#: Nearly all of it goes behind the masks, so what stands at the edge of the part
#: that was held moves into the 4 + 12 KB that are shown.
SHRINKS = b"password=" + b"x" * 990


@pytest.mark.parametrize("fill", [
    b"word " * 9 + b"word\n", b"word " * 10, SHRINKS + b"\n", SHRINKS + b" ",
], ids=["lines", "one line", "shrinking lines", "one shrinking line"])
def test_a_secret_at_a_cut_edge_never_shows(fill):
    """The token stands at every offset over each of the four places where something is cut."""
    size = 200_000
    raw = (fill * (size // len(fill) + 1))[:size]
    edges = [4 * 1024, 16 * 1024, size - 48 * 1024, size - 12 * 1024]
    for edge in edges:
        for shift in range(-len(TOKEN) - 1, 2):
            at = edge + shift
            data = raw[:at] + b" " + TOKEN.encode() + b" " + raw[at + len(TOKEN) + 2:]
            text, cut, masked = told(data + END)[1]
            assert cut
            for i in range(0, len(TOKEN) - 7, 4):
                assert TOKEN[i:i + 8] not in text, (edge, shift)
            assert masked <= 1 or b"password" in fill


@pytest.mark.parametrize("extra", ["", "Proc-Type: 4,ENCRYPTED\nDEK-Info: AES-256-CBC,00\n\n"])
@pytest.mark.parametrize("line_break", ["\n", "\r\n", "\\n"])
@pytest.mark.parametrize("fill", ["a line\n", SHRINKS.decode() + "\n"], ids=["lines", "shrinking lines"])
def test_a_private_key_that_reaches_over_a_cut_never_shows(extra, line_break, fill):
    body = "\n".join(f"{i:02d}" + "MIIEvQIBADANBgkq" * 3 for i in range(40))
    key = f"-----BEGIN RSA PRIVATE KEY-----\n{extra}{body}\n-----END RSA PRIVATE KEY-----".replace("\n", line_break)
    size = 210_000
    before = (fill * (size // len(fill) + 1))[:size]
    for edge in (4 * 1024, 16 * 1024, size - 48 * 1024, size - 12 * 1024):
        for shift in range(0, len(key) + 40, 97):
            at = edge - shift
            text = told((before[:at] + key + before[at + len(key):]).encode() + END)[1][0]
            assert "MIIEvQIBADAN" not in text, (edge, shift)


def test_masks_are_counted_once_each():
    data = f"{TOKEN}\npassword=hunter22\nAuthorization: Bearer abcdefghijk\n<redacted> <REDACTED>\n".encode()
    text, cut, masked = told(data + END)[1]
    assert not cut and masked == 3
    assert "hunter22" not in text and TOKEN not in text
    # ... and over the gap: one in the first part, two in the last
    long = TOKEN.encode() + b"\n" + b"line\n" * 50_000 + b"password=hunter22\n" + TOKEN.encode() + b"\n"
    assert told(long + END)[1][2] == 3


# ── what is registered ───────────────────────────────────────────────────────


async def test_windows_is_the_only_system(monkeypatch, device):
    monkeypatch.undo()
    assert set(device_exec._shells) == {"windows"}
    with pytest.raises(ValueError):
        await device_exec.check(Target("linux", "127.0.0.1", "weak", public(KEY), uuid.uuid4()))


def test_the_command_lines_fit_windows():
    windows = device_exec._shells["windows"]
    for command in (windows.start, windows.end(2**31 - 1, 2**63 - 1)):
        assert len(command) < 8000
        assert command.startswith(r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe ") and '"' not in command
    with pytest.raises(ValueError):
        device_exec.register("big", Shell("x" * 8000, "", lambda pid, started: ""))
    source = base64.b64decode(windows.end(12, 34).split()[-1]).decode("utf-16-le")
    assert "not ours" not in source and source.count("'unsure'") == 2
    assert source.startswith("$N=12;$T=34;\n$ProgressPreference")


def test_the_windows_starter_speaks_the_words_this_module_reads():
    start = base64.b64decode(device_exec._shells["windows"].start.split()[-1]).decode("utf-16-le")
    for word in ("done", "stopped", "time_limit", "not_ended", "no_job", "no_script"):
        assert word in start
    assert '$o.WriteLine();$o.WriteLine("$n end $x $y $r")' in start
