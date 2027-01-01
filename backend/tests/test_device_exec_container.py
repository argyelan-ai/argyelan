"""services/device_exec.py against a real sshd on a small Linux device in a container.

What is proven here needs real processes: that nothing of a script lives on,
however it ends. The container and its network are this module's own
(``argt-sshd-<random>``, label ``argyelan-test``), reachable from this machine
only, and go at the end. Who lives is looked up from outside, by root of the
container, never by what the starter says.

No check depends on how fast the machine is: what has to become true is waited
for, and every script would run far longer than any wait.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path

import asyncssh
import pytest
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.credential import Credential
from app.models.host import Host
from app.services import device_exec
from app.services.encryption import encrypt
from tests.conftest import test_engine
from tests.device_linux import HERE, shell
from tests.device_linux.relay import Relay

DOCKER = shutil.which("docker")
LABEL = "argyelan-test"
KEY = asyncssh.generate_private_key("ssh-ed25519")
PATIENCE_S = 120

#: A child, a grandchild and a grandchild in a session of its own.
FAMILY = "(sleep 7001 & sleep 7002) & (setsid sleep 7003 &) ; sleep 7004"

#: Everything that runs as the account, except the ssh server's own part.
LIVING = """
import os
for p in filter(str.isdigit, os.listdir('/proc')):
    try:
        if os.stat('/proc/' + p).st_uid != 1000: continue
        c = open('/proc/%s/cmdline' % p).read().replace(chr(0), ' ').strip()
    except OSError: continue
    if c and not c.startswith('sshd'): print('starter' if 'prctl(36' in c else c.splitlines()[0])
"""


def _docker_ok() -> bool:
    try:
        return DOCKER is not None and subprocess.run([DOCKER, "info"], capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


pytestmark = [
    pytest.mark.skipif(not _docker_ok(), reason="needs a docker daemon"),
    pytest.mark.throwaway_docker,
]


def docker(*args: str, text: str | None = None, check: bool = True) -> str:
    done = subprocess.run([DOCKER, *args], input=text, capture_output=True, text=True, timeout=600)
    assert not check or done.returncode == 0, f"docker {args[0]}: {done.stderr[-2000:]}"
    return done.stdout


class Box:
    def __init__(self, name: str) -> None:
        self.name = name

    def sh(self, command: str, text: str | None = None) -> str:
        return docker("exec", "-i", self.name, "sh", "-c", command, text=text)

    @property
    def port(self) -> int:
        return int(docker("port", self.name, "22/tcp").splitlines()[0].rpartition(":")[2])

    def living(self) -> list[str]:
        return sorted(docker("exec", self.name, "python3", "-c", LIVING).splitlines())

    def scripts(self) -> list[str]:
        return [c for c in self.living() if c != "starter"]

    async def until(self, true) -> float:
        """Waits until ``true(living)``; returns the seconds it took."""
        began = time.monotonic()
        while not true(living := await asyncio.to_thread(self.living)):
            assert time.monotonic() - began < PATIENCE_S, living
            await asyncio.sleep(0.05)
        return time.monotonic() - began


@pytest.fixture(scope="module")
def box():
    name = f"argt-sshd-{secrets.token_hex(4)}"
    try:
        docker("build", "-q", "-t", name, "--label", LABEL, str(HERE))
        # Never a network without a range of its own: docker could pick one that
        # covers the home network, for every other container too.
        for _ in range(20):
            subnet = f"10.250.{secrets.randbelow(256)}.{secrets.randbelow(16) * 16}/28"
            if docker("network", "create", "--label", LABEL, "--subnet", subnet, name, check=False):
                break
        else:
            pytest.fail("no free range for the test network")
        docker("run", "-d", "--rm", "--name", name, "--label", LABEL, "--network", name,
               "-p", "127.0.0.1::22", "--memory", "256m", "--pids-limit", "200", name)
        box = Box(name)
        box.sh("cat > /home/device/.ssh/authorized_keys; chown device /home/device/.ssh/authorized_keys",
               KEY.export_public_key().decode())
        until = time.monotonic() + PATIENCE_S
        while "SSH-2.0" not in box.sh("echo | nc -w 1 127.0.0.1 22 || true"):
            assert time.monotonic() < until
            time.sleep(0.1)
        box.host_key = " ".join(box.sh("cat /etc/ssh/ssh_host_ed25519_key.pub").split()[:2])
        yield box
    finally:
        docker("rm", "-f", name, check=False)
        docker("network", "rm", name, check=False)
        docker("rmi", "-f", name, check=False)


@pytest.fixture
async def target(box, monkeypatch):
    monkeypatch.setattr("app.database.engine", test_engine)
    monkeypatch.setattr(device_exec, "_shells", dict(device_exec._shells))
    device_exec.register("linux", shell())
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = Credential(name="device", credential_type="ssh_key",
                         encrypted_data=encrypt(json.dumps({"private_key_pem": KEY.export_private_key().decode()})))
        s.add(row)
        await s.commit()
    await box.until(lambda living: not living)
    yield device_exec.Target("linux", "127.0.0.1", "device", box.host_key, row.id, box.port)
    async with AsyncSession(test_engine) as s:
        assert (await s.exec(select(Host))).all() == []


def running(target, script, limit=600, stop=None, after_send=None, numbers=None):
    async def started(pid, pid_started):
        if numbers is not None:
            numbers.extend([pid, pid_started])
        if after_send:
            after_send()
        return True

    return asyncio.create_task(
        device_exec.run(target, script, limit, started=started, stop=stop or asyncio.Event()))


async def test_text_arrives_unharmed_and_so_does_the_exit_code(target):
    hard = "äöü ß é € 🦊 'single' \"double\" `tick` $HOME \\n %d\n"  # lang-de-ok
    frame = "cat <<'E_O_F'\n{}E_O_F\nexit 7"
    room = device_exec.MAX_SCRIPT - len(frame.format("").encode())
    text = hard * (room // len(hard.encode()))
    text = "x" * (room - len(text.encode())) + text
    script = frame.format(text)
    assert len(script.encode()) == 5600
    assert await running(target, script) == device_exec.Ended("done", 7, text, False, 0)
    with pytest.raises(ValueError):
        await running(target, script + "x")


@pytest.mark.parametrize("script, output", [
    ("printf x", "x"), ("echo x", "x\n"), ("true", ""), ("echo out; echo err >&2", "out\nerr\n"),
    ("echo 0123456789abcdef end 0 stopped 0", "0123456789abcdef end 0 stopped 0\n"),
])
async def test_the_output_is_exactly_the_scripts(target, script, output):
    assert await running(target, script) == device_exec.Ended("done", 0, output, False, 0)


@pytest.mark.parametrize("after", [0, 0.2, 0.5, 1, 2])
async def test_after_a_stop_nothing_lives(box, target, after):
    stop, loop = asyncio.Event(), asyncio.get_running_loop()
    ended = await running(target, FAMILY, stop=stop, after_send=lambda: loop.call_later(after, stop.set))
    assert ended.word == "stopped" and ended.exit_code is None
    assert await asyncio.to_thread(box.scripts) == []  # at once: the end line is the proof
    await box.until(lambda living: not living)


async def test_all_four_are_seen_alive_and_then_stopped(box, target):
    """The positive control of every 'nothing lives' here."""
    stop = asyncio.Event()
    run = running(target, FAMILY, stop=stop)
    await box.until(lambda living: {f"sleep 700{i}" for i in (1, 2, 3, 4)} <= set(living) and "starter" in living)
    stop.set()
    assert (await run).word == "stopped"
    assert await asyncio.to_thread(box.scripts) == []


async def test_at_the_limit_nothing_lives(box, target):
    ended = await running(target, "echo before; " + FAMILY, limit=3)
    assert (ended.word, ended.exit_code, ended.output) == ("time_limit", None, "before\n")
    assert await asyncio.to_thread(box.scripts) == []


async def test_what_a_script_leaves_behind_ends_with_it(box, target):
    ended = await running(target, "(setsid sleep 7003 &); echo done")
    assert ended == device_exec.Ended("done", 0, "done\n", False, 0)
    assert await asyncio.to_thread(box.scripts) == []


@pytest.mark.parametrize("answer", [False, True])
async def test_without_a_yes_the_script_never_ran(box, target, answer):
    stop = asyncio.Event()

    async def started(_pid, _pid_started):
        if answer:
            stop.set()
        return answer

    made = f"/tmp/made-{secrets.token_hex(4)}"
    ended = await device_exec.run(target, f"touch {made}", 60, started=started, stop=stop)
    assert ended == device_exec.Ended("not_sent")
    await box.until(lambda living: not living)
    assert "no" in await asyncio.to_thread(box.sh, f"test -e {made} && echo yes || echo no")


# ── this side dies, freezes, or is flooded ───────────────────────────────────


def runner(target, runs, **more) -> subprocess.Popen:
    job = {"pem": KEY.export_private_key().decode(), "runs": runs, **more, "target": {
        "system": "linux", "address": target.address, "account": target.account,
        "host_key": target.host_key, "port": target.port}}
    process = subprocess.Popen([sys.executable, "-m", "tests.device_linux.runner"], cwd=Path(__file__).parents[1],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=dict(os.environ))
    process.stdin.write(json.dumps(job))
    process.stdin.close()
    return process


async def test_when_this_side_is_killed_nothing_lives(box, target):
    process = runner(target, [[FAMILY, 600]])
    try:
        await box.until(lambda living: {"sleep 7001", "sleep 7003"} <= set(living))
    finally:
        process.kill()
        process.wait()
        process.stdout.close()
    took = await box.until(lambda living: not living)
    print(f"nothing lived after {took:.1f} s")


async def test_when_this_side_freezes_the_device_keeps_the_limit(box, target):
    made = f"/tmp/made-{secrets.token_hex(4)}"
    process = runner(target, [[f"touch {made}; {FAMILY}", 3]], freeze=True)
    try:
        until = time.monotonic() + PATIENCE_S
        while "yes" not in await asyncio.to_thread(box.sh, f"test -e {made} && echo yes || echo no"):
            assert time.monotonic() < until and process.poll() is None
        await box.until(lambda living: not living)
        assert process.poll() is None  # it was there all the time, and frozen
    finally:
        process.kill()
        process.wait()
        process.stdout.close()


async def test_200_mb_of_output_do_not_stay_in_memory(target):
    size = 200_000_000
    process = runner(target, [
        ["yes line | head -c 1000000; echo last words", 600],  # warm: everything is loaded
        [f"yes line | head -c {size}; echo last words", 600],
        [f"head -c {size} /dev/zero | tr '\\0' x; printf ' last words'", 600],
    ])
    try:
        out = await asyncio.to_thread(process.stdout.read)
    finally:
        process.kill()
        process.wait()
        process.stdout.close()
    warm, lines, one_line = (json.loads(line) for line in out.splitlines())
    for ended in (lines, one_line):
        assert (ended["word"], ended["exit_code"], ended["cut"]) == ("done", 0, True)
        assert ended["output"].rstrip().endswith("last words")
        assert len(ended["output"]) <= 16 * 1024 + 1
        print("memory grew by", (ended["peak"] - warm["peak"]) / 1e6, "MB")
        assert ended["peak"] - warm["peak"] < 20_000_000


# ── from a second connection ─────────────────────────────────────────────────


async def test_end_ends_a_running_one_and_only_that(box, target):
    numbers: list[int] = []
    run = running(target, FAMILY, numbers=numbers)
    await box.until(lambda living: {"sleep 7001", "sleep 7003"} <= set(living))
    pid, pid_started = numbers

    assert await device_exec.end(target, pid, pid_started + 1000) is True  # the number is another one's
    assert {"sleep 7001", "sleep 7003", "starter"} <= set(await asyncio.to_thread(box.living))

    assert await device_exec.end(target, pid, pid_started + 50) is True  # half a second: still the same one
    assert (await run).word in ("stopped", "connection_lost")
    await box.until(lambda living: not living)
    assert await device_exec.end(target, pid, pid_started) is True  # gone


# ── the network falls silent ─────────────────────────────────────────────────


async def test_a_silent_network(box, target):
    """Neither side hears that the connection is over: a relay in between stops passing anything on."""
    async with Relay(target.port) as relay:
        target = dataclasses.replace(target, port=relay.port)
        short, long = [], []
        runs = [running(target, "sleep 7005", limit=90, numbers=short),
                running(target, "sleep 7006", limit=600, numbers=long)]
        await box.until(lambda living: {"sleep 7005", "sleep 7006"} <= set(living))
        relay.silence()
        began = time.monotonic()

        assert await device_exec.end(target, *long) is False
        ended = await asyncio.gather(*runs)
        print(f"lost after {time.monotonic() - began:.1f} s")
        assert [e.word for e in ended] == ["connection_lost"] * 2
        assert await asyncio.to_thread(box.scripts) == ["sleep 7005", "sleep 7006"]  # both live on

        await box.until(lambda living: "sleep 7005" not in living)  # held by the starter itself
        print(f"at its limit after {time.monotonic() - began:.1f} s")
        assert "sleep 7006" in await asyncio.to_thread(box.scripts)
        assert await device_exec.end(target, *long) is False

        relay.speak()
        assert "sleep 7006" in await asyncio.to_thread(box.scripts)
        assert await device_exec.end(target, *long) is True
        await box.until(lambda living: not living)


async def test_an_error_while_looking_is_not_an_end(box, target):
    """Process 1 is root's: the account may look at it and not end it."""
    begun = int(box.sh("cat /proc/1/stat").rpartition(")")[2].split()[19])
    assert await device_exec.end(target, 1, begun) is False


@pytest.mark.parametrize("cut", [1, 2, 4, 5, 8, 40])
async def test_a_line_that_was_cut_off_runs_nothing(box, target, cut):
    """The words of the line are the ones run() sends; the input ends in the middle of them."""
    made = f"/tmp/made-{secrets.token_hex(4)}"
    script = f"touch {made};" * 12
    line = device_exec._script_line(shell().work, script.encode()).decode().rstrip("\n")
    told = docker("exec", "-i", "-u", "device", box.name, "python3", "-c", (HERE / "start.py").read_text(),
                  text=f"0123456789abcdef 60\n{line[:-cut]}", check=False)  # code 75
    assert told.splitlines()[1:] == ["0123456789abcdef end 75 no_script 0"]
    assert "no" in box.sh(f"test -e {made} && echo yes || echo no")
    # ... and the whole of it does run.
    assert (await running(target, script)).word == "done"
    assert "yes" in box.sh(f"test -e {made} && echo yes || echo no")
