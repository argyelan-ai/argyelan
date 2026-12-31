"""ADR-122 §2, §3, §6: a place's new limits, its seccomp profile, the check of
a running place, and the start of the screen keeper (bauplan B2)."""
from __future__ import annotations

import copy
import json
import os
from dataclasses import replace
from decimal import Decimal

import fakeredis.aioredis
import pytest

from app.config import (CHAT_PLACE_MEMORY_MB_DEFAULT, CHAT_PLACE_MEMORY_MB_MAX, CHAT_PLACE_MEMORY_MB_MIN,
                        Settings, settings)
from app.services import place_template, places
from app.services.place_template import (MEMORY_LIMIT_BYTES, PIDS_LIMIT, PREVIOUS_LIMITS, SECCOMP_PROFILE, Template,
                                         check_place_inspect, memory_text, place_env, seccomp_profile)
from tests.place_fakes import IMAGE, IMAGE_ID, MODEL_ID, _doc_from_run, build, make_place, make_runtime, row

GIB = 1024 ** 3


def _template() -> Template:
    import uuid

    pid = uuid.uuid4()
    return Template(place_id=pid, name=f"mc-place-{pid}", image=IMAGE, folder=f"/h/.mc/places/{pid}",
                    key_file=None, env=place_env(MODEL_ID))


def _made(t: Template) -> dict:
    return _doc_from_run(t.run_args(), {IMAGE: IMAGE_ID})


def _made_before(t: Template) -> dict:
    """A container as the template made it before ADR-122: 1 GiB, Docker's own
    second gigabyte of swap, 512 processes, Docker's default seccomp."""
    doc = _made(t)
    host = doc["HostConfig"]
    host.update(Memory=PREVIOUS_LIMITS["memory"], MemorySwap=2 * GIB, PidsLimit=PREVIOUS_LIMITS["pids"])
    host["SecurityOpt"] = [o for o in host["SecurityOpt"] if not o.startswith("seccomp=")]
    return doc


# ── the profile ─────────────────────────────────────────────────────────


def test_the_profile_is_dockers_default_plus_the_four_calls_of_the_sandbox():
    profile = json.loads(SECCOMP_PROFILE.read_text())
    assert profile["defaultAction"] == "SCMP_ACT_ERRNO"
    allowed_always = [r for r in profile["syscalls"]
                      if r["action"] == "SCMP_ACT_ALLOW" and not r.get("includes") and not r.get("excludes")
                      and not r.get("args")]
    added = [r for r in allowed_always if set(r["names"]) & {"unshare", "setns", "chroot"}]
    assert len(added) == 1 and sorted(added[0]["names"]) == ["chroot", "clone", "setns", "unshare"]
    # nothing else that Docker keeps for CAP_SYS_ADMIN is opened
    for rule in allowed_always:
        assert not set(rule["names"]) & {"mount", "bpf", "ptrace", "pivot_root", "init_module", "kexec_load"}


#: The address families a place may open a socket in, as Docker's default
#: allows them below AF_NETLINK (16): unix, inet, inet6 and a few old ones.
_FAMILIES_BELOW_NETLINK = {0, 1, 2, 7, 8, 9, 10, 13, 14, 15}


def _socket_rules(profile: dict) -> list[dict]:
    return [r for r in profile["syscalls"] if "socket" in r["names"] and r["action"] == "SCMP_ACT_ALLOW"]


def test_netlink_only_for_routes_and_no_family_above_it():
    """User namespaces (the sandbox's price) give a program CAP_NET_ADMIN in
    a namespace of its own, and with it nf_tables: kernel surface the place
    does not need. A netlink socket only for NETLINK_ROUTE (protocol 0);
    nothing above AF_NETLINK (packet sockets, vsock, XDP, Bluetooth, ...).
    Conditions on the same argument are OR in runc, on two arguments AND."""
    profile = json.loads(SECCOMP_PROFILE.read_text())
    rules = _socket_rules(profile)
    allowed, netlink = set(), []
    for rule in rules:
        assert len(rule["names"]) == 1 and not rule.get("includes") and not rule.get("excludes"), rule
        args = {a["index"]: a for a in rule["args"]}
        family = args[0]
        if family["value"] == 16:
            assert family["op"] == "SCMP_CMP_EQ" and args.get(2) == {"index": 2, "value": 0,
                                                                     "op": "SCMP_CMP_EQ"}, rule
            netlink.append(rule)
        elif family["op"] == "SCMP_CMP_LT":
            allowed |= set(range(family["value"]))
            assert len(rule["args"]) == 1
        else:
            assert family["op"] == "SCMP_CMP_EQ" and len(rule["args"]) == 1, rule
            allowed.add(family["value"])
    assert len(netlink) == 1
    assert allowed == _FAMILIES_BELOW_NETLINK, sorted(allowed)
    # socketcall carries its arguments behind a pointer: seccomp cannot look at them
    assert not any("socketcall" in r["names"] for r in profile["syscalls"] if r["action"] == "SCMP_ACT_ALLOW")


def test_the_profile_is_in_the_backend_image():
    """The Docker CLI reads it in the backend's container: it must be inside
    what the backend image copies (backend/)."""
    from pathlib import Path

    backend = Path(__file__).resolve().parents[1]
    assert SECCOMP_PROFILE.resolve().is_relative_to(backend / "app")


# ── what a new place is made with ───────────────────────────────────────


def test_a_new_place_has_the_limits_of_adr_122():
    run = _template().run_args()

    def value(flag: str) -> str:
        return run[run.index(flag) + 1]

    assert int(value("--memory")) == MEMORY_LIMIT_BYTES == 1536 * 1024 ** 2
    assert int(value("--memory-swap")) == MEMORY_LIMIT_BYTES  # no hidden swap
    assert int(value("--pids-limit")) == PIDS_LIMIT == 2048
    opts = [run[i + 1] for i, a in enumerate(run) if a == "--security-opt"]
    assert "no-new-privileges" in opts and f"seccomp={SECCOMP_PROFILE}" in opts
    assert not any("unconfined" in o for o in opts)


def test_chat_place_memory_setting_defaults_and_allows_only_1024_to_65536(monkeypatch):
    monkeypatch.delenv("CHAT_PLACE_MEMORY_MB", raising=False)
    assert Settings(_env_file=None).chat_place_memory_mb == CHAT_PLACE_MEMORY_MB_DEFAULT == 1536
    assert Settings(_env_file=None, chat_place_memory_mb=CHAT_PLACE_MEMORY_MB_MIN).chat_place_memory_mb == 1024
    assert Settings(_env_file=None, chat_place_memory_mb=CHAT_PLACE_MEMORY_MB_MAX).chat_place_memory_mb == 65536
    monkeypatch.setenv("CHAT_PLACE_MEMORY_MB", "4096")
    assert Settings(_env_file=None).chat_place_memory_mb == 4096


@pytest.mark.parametrize("bad", [0, 1023, 65537, -1, "many", "", "1.5"])
def test_chat_place_memory_setting_refuses_anything_else(monkeypatch, bad):
    from pydantic import ValidationError

    monkeypatch.delenv("CHAT_PLACE_MEMORY_MB", raising=False)
    with pytest.raises(ValidationError, match="CHAT_PLACE_MEMORY_MB"):
        if isinstance(bad, str):
            monkeypatch.setenv("CHAT_PLACE_MEMORY_MB", bad)
            Settings(_env_file=None)
        else:
            Settings(_env_file=None, chat_place_memory_mb=bad)


def test_a_new_place_uses_the_configured_memory(monkeypatch):
    monkeypatch.setattr(settings, "chat_place_memory_mb", 4096)
    run = _template().run_args()

    def value(flag: str) -> str:
        return run[run.index(flag) + 1]

    assert int(value("--memory")) == 4096 * 1024 ** 2
    assert int(value("--memory-swap")) == 4096 * 1024 ** 2
    assert int(value("--pids-limit")) == PIDS_LIMIT


def test_a_new_place_passes_its_own_check():
    t = _template()
    assert check_place_inspect(_made(t), t, IMAGE_ID) == []


def test_chat_place_cpus_defaults_empty_zero_and_accepts_two_decimals(monkeypatch):
    monkeypatch.setattr(os, "cpu_count", lambda: 64)
    monkeypatch.delenv("CHAT_PLACE_CPUS", raising=False)
    assert Settings(_env_file=None).chat_place_cpus == Decimal(0)
    for raw, expected in (("", 0), ("0", 0), ("0.0", 0), ("0.5", Decimal("0.5")),
                          ("1.1", Decimal("1.1")), ("0.7", Decimal("0.7")),
                          ("2.01", Decimal("2.01"))):
        monkeypatch.setenv("CHAT_PLACE_CPUS", raw)
        assert Settings(_env_file=None).chat_place_cpus == Decimal(expected)


@pytest.mark.parametrize("bad", ["-1", "0.49", "many", "2.333", "1e2", "NaN", "inf", True])
def test_chat_place_cpus_refuses_anything_else(monkeypatch, bad):
    from pydantic import ValidationError

    monkeypatch.setattr(os, "cpu_count", lambda: 64)
    monkeypatch.delenv("CHAT_PLACE_CPUS", raising=False)
    with pytest.raises(ValidationError, match="CHAT_PLACE_CPUS"):
        if isinstance(bad, str):
            monkeypatch.setenv("CHAT_PLACE_CPUS", bad)
            Settings(_env_file=None)
        else:
            Settings(_env_file=None, chat_place_cpus=bad)


def test_chat_place_cpus_stops_at_the_machines_core_count(monkeypatch):
    from pydantic import ValidationError

    monkeypatch.setattr(os, "cpu_count", lambda: 2)
    monkeypatch.setenv("CHAT_PLACE_CPUS", "3")
    with pytest.raises(ValidationError, match=r"CHAT_PLACE_CPUS.*3.*2"):
        Settings(_env_file=None)
    monkeypatch.setenv("CHAT_PLACE_CPUS", "2")
    assert Settings(_env_file=None).chat_place_cpus == Decimal(2)
    monkeypatch.setattr(os, "cpu_count", lambda: None)
    monkeypatch.setenv("CHAT_PLACE_CPUS", "64")
    assert Settings(_env_file=None).chat_place_cpus == Decimal(64)


def test_no_cpus_setting_leaves_the_start_command_and_inspect_as_today(monkeypatch):
    monkeypatch.setattr(settings, "chat_place_cpus", Decimal(0))
    t = _template()
    run = t.run_args()
    assert "--cpus" not in run
    doc = _made(t)
    assert doc["HostConfig"]["NanoCpus"] == 0
    assert check_place_inspect(doc, t, IMAGE_ID) == []


# Measured on Docker 29.8 (create, then inspect NanoCpus).
@pytest.mark.parametrize("text,nanos", [
    ("2.01", 2_010_000_000),
    ("1.1", 1_100_000_000),
    ("0.7", 700_000_000),
    ("2.33", 2_330_000_000),
    ("1.13", 1_130_000_000),
    (".5", 500_000_000),
    ("4", 4_000_000_000),
])
def test_docker_measured_cpus_map_to_exact_nanocpus(monkeypatch, text, nanos):
    monkeypatch.setattr(settings, "chat_place_cpus", Decimal(text))
    t = _template()
    run = t.run_args()
    assert run[run.index("--cpus") + 1] == format(Decimal(text).normalize(), "f")
    assert t.cpus_nanos == nanos
    doc = _made(t)
    assert doc["HostConfig"]["NanoCpus"] == nanos
    assert check_place_inspect(doc, t, IMAGE_ID) == []


@pytest.mark.parametrize("nano,ok", [
    (0, True), (500_000_000, True), (2_000_000_000, True), (2_010_000_000, True),
    (None, False), (-1, False), (499_999_999, False), (False, False), ("2000000000", False),
])
def test_while_running_any_allowed_cpu_limit_is_accepted(monkeypatch, nano, ok):
    monkeypatch.setattr(settings, "chat_place_cpus", Decimal("2"))
    t = _template()
    doc = _made(t)
    if nano is None:
        doc["HostConfig"].pop("NanoCpus", None)
    else:
        doc["HostConfig"]["NanoCpus"] = nano
    assert ("cpu_limit" in check_place_inspect(doc, t, IMAGE_ID, previous=True)) is (not ok)
    if nano != 2_000_000_000:
        assert "cpu_limit" in check_place_inspect(doc, t, IMAGE_ID)


def test_a_computer_made_with_a_cpu_limit_is_refused_when_the_limit_goes_back_to_no_limit(monkeypatch):
    monkeypatch.setattr(settings, "chat_place_cpus", Decimal("2"))
    t = _template()
    old = _made(t)
    assert check_place_inspect(old, t, IMAGE_ID) == []
    monkeypatch.setattr(settings, "chat_place_cpus", Decimal(0))
    new = replace(t, cpus=Decimal(0))
    assert new.cpus_nanos == 0
    assert "cpu_limit" in check_place_inspect(old, new, IMAGE_ID)
    assert check_place_inspect(old, new, IMAGE_ID, previous=True) == []


def test_missing_nanocpus_fails_even_when_no_limit_is_configured(monkeypatch):
    monkeypatch.setattr(settings, "chat_place_cpus", Decimal(0))
    t = _template()
    doc = _made(t)
    doc["HostConfig"].pop("NanoCpus", None)
    assert "cpu_limit" in check_place_inspect(doc, t, IMAGE_ID)


# ── the outside check, one wrong profile or limit at a time ─────────────


def _dockers_default() -> dict:
    p = copy.deepcopy(seccomp_profile())
    p["syscalls"] = [r for r in p["syscalls"] if not set(r["names"]) & {"chroot"} or r.get("includes")]
    return p


def _wider() -> dict:
    p = copy.deepcopy(seccomp_profile())
    p["syscalls"].append({"names": ["mount", "ptrace"], "action": "SCMP_ACT_ALLOW"})
    return p


def _set_seccomp(value):
    def change(doc):
        opts = [o for o in doc["HostConfig"]["SecurityOpt"] if not o.startswith("seccomp=")]
        if value is not None:
            opts.append("seccomp=" + (value if isinstance(value, str) else json.dumps(value())))
        doc["HostConfig"]["SecurityOpt"] = opts
    return change


def _set(key, value):
    def change(doc):
        doc["HostConfig"][key] = value
    return change


@pytest.fixture(params=[
    ("no profile (Docker's own default)", _set_seccomp(None), "seccomp_profile_not_the_template",
     "seccomp_profile_not_the_template"),
    ("Docker's default without the four calls", _set_seccomp(_dockers_default), "seccomp_profile_not_the_template",
     "seccomp_profile_not_the_template"),
    ("a wider profile", _set_seccomp(_wider), "seccomp_profile_not_the_template",
     "seccomp_profile_not_the_template"),
    ("a profile that is not JSON", _set_seccomp("/etc/x.json"), "seccomp_profile_not_the_template",
     "seccomp_profile_not_the_template"),
    ("unconfined", _set_seccomp("unconfined"), "security_profile_unconfined", "security_profile_unconfined"),
    ("hidden swap", _set("MemorySwap", 2 * MEMORY_LIMIT_BYTES), "memory_swap", "memory_swap"),
    ("unlimited swap", _set("MemorySwap", -1), "memory_swap", "memory_swap"),
    ("old memory", _set("Memory", GIB), "memory_limit", "memory_swap"),
    ("old process limit", _set("PidsLimit", 512), "pids_limit", "pids_limit"),
], ids=lambda case: case[0])
def deviation(request):
    return request.param


def test_each_deviation_is_caught_at_a_start(deviation):
    _, change, code, _ = deviation
    t = _template()
    doc = _made(t)
    change(doc)
    assert code in check_place_inspect(doc, t, IMAGE_ID)


def test_while_it_runs_only_the_whole_old_shape_is_accepted(deviation):
    """``previous`` accepts a container made before ADR-122 as a whole, a
    container of any allowed limit (swap = memory), never one wrong value."""
    _, change, _, running_code = deviation
    t = _template()
    doc = _made(t)
    change(doc)
    assert running_code in check_place_inspect(doc, t, IMAGE_ID, previous=True)


@pytest.mark.parametrize("mb", [CHAT_PLACE_MEMORY_MB_MIN, 2048, 4096, CHAT_PLACE_MEMORY_MB_MAX])
def test_while_it_runs_a_place_with_another_allowed_limit_is_accepted(mb):
    t = _template()
    doc = _made(t)
    doc["HostConfig"].update(Memory=mb * 1024 ** 2, MemorySwap=mb * 1024 ** 2)
    assert check_place_inspect(doc, t, IMAGE_ID, previous=True) == []
    assert check_place_inspect(doc, t, IMAGE_ID)  # the next start makes it new


@pytest.mark.parametrize("memory,swap,code", [
    (0, 0, "memory_limit"),
    (None, None, "memory_limit"),
    (1023 * 1024 ** 2, 1023 * 1024 ** 2, "memory_limit"),
    (65537 * 1024 ** 2, 65537 * 1024 ** 2, "memory_limit"),
    (2048 * 1024 ** 2, 3072 * 1024 ** 2, "memory_swap"),
    (2048 * 1024 ** 2, 2048 * 1024 ** 2 + 1, "memory_swap"),
])
def test_while_it_runs_a_bad_limit_is_still_refused(memory, swap, code):
    t = _template()
    doc = _made(t)
    if memory is None:
        doc["HostConfig"].pop("Memory", None)
        doc["HostConfig"].pop("MemorySwap", None)
    else:
        doc["HostConfig"].update(Memory=memory, MemorySwap=swap)
    assert code in check_place_inspect(doc, t, IMAGE_ID, previous=True)


def test_a_place_made_before_runs_on_but_is_made_new_at_a_start():
    t = _template()
    old = _made_before(t)
    assert check_place_inspect(old, t, IMAGE_ID, previous=True) == []
    assert {"memory_limit", "pids_limit", "seccomp_profile_not_the_template", "memory_swap"} <= set(
        check_place_inspect(old, t, IMAGE_ID))


def test_an_old_place_with_wrong_swap_is_not_accepted_while_it_runs():
    t = _template()
    old = _made_before(t)
    old["HostConfig"]["MemorySwap"] = -1
    assert "memory_swap" in check_place_inspect(old, t, IMAGE_ID, previous=True)


@pytest.fixture(params=["seccomp", "memory", "pids"])
def half_old(request):
    """Old in one value, new in the others: not a shape MC ever made."""
    t = _template()
    doc = _made(t)
    if request.param == "seccomp":
        _set_seccomp(None)(doc)
    elif request.param == "memory":
        doc["HostConfig"]["Memory"] = PREVIOUS_LIMITS["memory"]
    else:
        doc["HostConfig"]["PidsLimit"] = PREVIOUS_LIMITS["pids"]
    return t, doc


def test_half_old_is_caught_also_while_it_runs(half_old):
    t, doc = half_old
    assert check_place_inspect(doc, t, IMAGE_ID, previous=True)


# ── the manager: keeper start, a running old place, its renewal ─────────


@pytest.fixture
async def rig(tmp_path):
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    manager, docker, daemon, guard, clock = build(tmp_path, redis=r)
    runtime = await make_runtime()
    yield manager, docker, runtime
    await r.aclose()


async def test_the_keeper_starts_as_its_own_user_when_a_place_comes_up(rig):
    manager, docker, runtime = rig
    pid = await make_place(runtime)
    assert (await manager.ensure_on(pid)).status == "ready"
    name = manager.name(pid)
    assert docker.keepers == [(name, ["-d", "-u", "screen"])]
    run = next(c for c in docker.calls if c[0] == "run")
    keeper = next(c for c in docker.calls if c[-1] == "place-screen-keeper")
    assert docker.calls.index(keeper) > docker.calls.index(run)


async def test_an_image_without_the_screen_still_starts(rig, caplog):
    manager, docker, runtime = rig
    pid = await make_place(runtime)
    docker.no_screen_user.add(manager.name(pid))
    assert (await manager.ensure_on(pid)).status == "ready"
    assert (await row(pid)).state == "on"
    assert "place_screen_keeper_not_started" in caplog.text


async def test_the_minute_loop_brings_a_dead_keeper_back(rig):
    manager, docker, runtime = rig
    pid = await make_place(runtime)
    await manager.ensure_on(pid)
    docker.keepers.clear()
    await manager.reconcile()
    assert docker.keepers == [(manager.name(pid), ["-d", "-u", "screen"])]


async def test_a_running_place_from_before_is_not_stopped_and_is_made_new_at_its_next_start(rig):
    manager, docker, runtime = rig
    pid = await make_place(runtime)
    await manager.ensure_on(pid)
    name = manager.name(pid)
    t = manager._template(pid, False, {})
    old = _made_before(t)
    old["Name"] = "/" + name
    docker.containers[name] = old  # as if made by the backend before ADR-122
    await manager.reconcile()
    assert (await row(pid)).state == "on" and docker.status(name) == "running"
    assert not any(c[0] in ("stop", "rm") for c in docker.calls)
    # It goes off (quiet for long, or the operator); the next start renews it.
    await manager.turn_off(pid)
    docker.calls.clear()
    assert (await manager.ensure_on(pid)).status == "ready"
    assert ["rm", "-f", name] in docker.calls and any(c[0] == "run" for c in docker.calls)
    assert docker.containers[name]["HostConfig"]["Memory"] == MEMORY_LIMIT_BYTES


async def test_a_running_place_with_another_allowed_limit_keeps_running_until_its_next_start(rig, monkeypatch):
    manager, docker, runtime = rig
    pid = await make_place(runtime)
    name = manager.name(pid)
    monkeypatch.setattr(settings, "chat_place_memory_mb", 2048)
    await manager.ensure_on(pid)
    assert docker.containers[name]["HostConfig"]["Memory"] == 2048 * 1024 ** 2
    env = next(c for c in docker.calls if c[0] == "run")
    assert "MC_PLACE_MEMORY_MB=2048" in env and "MC_PLACE_MEMORY=2 GB" in env
    # The operator changes the setting and restarts the backend.
    monkeypatch.setattr(settings, "chat_place_memory_mb", 4096)
    docker.calls.clear()
    await manager.reconcile()
    await manager.ensure_on(pid)  # it is on and answers ready
    assert (await row(pid)).state == "on" and docker.status(name) == "running"
    assert not any(c[0] in ("stop", "rm", "run") for c in docker.calls)
    assert docker.containers[name]["HostConfig"]["Memory"] == 2048 * 1024 ** 2
    # Its next start (off) makes it new with the new limit and tells the agent.
    await manager.turn_off(pid)
    docker.calls.clear()
    assert (await manager.ensure_on(pid)).status == "ready"
    assert ["rm", "-f", name] in docker.calls and any(c[0] == "run" for c in docker.calls)
    assert docker.containers[name]["HostConfig"]["Memory"] == 4096 * 1024 ** 2
    run = next(c for c in docker.calls if c[0] == "run")
    assert "MC_PLACE_MEMORY_MB=4096" in run and "MC_PLACE_MEMORY=4 GB" in run


async def test_a_new_place_that_got_another_limit_than_asked_does_not_come_up(rig):
    """The check after a start is strict: every allowed limit is only for one that runs already."""
    manager, docker, runtime = rig
    pid = await make_place(runtime)

    async def shrinks(args):
        ran = await docker(args)
        if args[0] == "run":
            docker.containers[manager.name(pid)]["HostConfig"].update(Memory=2048 * 1024 ** 2, MemorySwap=2048 * 1024 ** 2)
        return ran

    manager._docker = shrinks
    assert (await manager.ensure_on(pid)).status != "ready"


async def test_a_new_place_starts_with_the_configured_cpu_limit(rig, monkeypatch):
    manager, docker, runtime = rig
    monkeypatch.setattr(settings, "chat_place_cpus", Decimal("2"))
    pid = await make_place(runtime)
    assert (await manager.ensure_on(pid)).status == "ready"
    run = next(c for c in docker.calls if c[0] == "run")
    assert run[run.index("--cpus") + 1] == "2"
    assert docker.containers[manager.name(pid)]["HostConfig"]["NanoCpus"] == 2_000_000_000


async def test_a_new_place_that_got_another_cpu_limit_does_not_come_up(rig, monkeypatch):
    manager, docker, runtime = rig
    monkeypatch.setattr(settings, "chat_place_cpus", Decimal("2"))
    pid = await make_place(runtime)

    async def removes_limit(args):
        ran = await docker(args)
        if args[0] == "run":
            docker.containers[manager.name(pid)]["HostConfig"]["NanoCpus"] = 0
        return ran

    manager._docker = removes_limit
    assert (await manager.ensure_on(pid)).status != "ready"


async def test_backend_and_worker_with_different_cpu_limits_do_not_refuse_each_other(rig, monkeypatch):
    manager, docker, runtime = rig
    pid = await make_place(runtime)
    name = manager.name(pid)
    monkeypatch.setattr(settings, "chat_place_cpus", Decimal("2"))
    assert (await manager.ensure_on(pid)).status == "ready"
    # The other process has another value and checks the running computer.
    monkeypatch.setattr(settings, "chat_place_cpus", Decimal("4"))
    docker.calls.clear()
    await manager.reconcile()
    await manager.ensure_on(pid)
    assert (await row(pid)).state == "on" and docker.status(name) == "running"
    assert not any(c[0] in ("stop", "rm", "run") for c in docker.calls)
    assert docker.containers[name]["HostConfig"]["NanoCpus"] == 2_000_000_000


async def test_a_computer_from_before_the_cpus_setting_is_renewed_at_its_next_start(rig, monkeypatch):
    manager, docker, runtime = rig
    pid = await make_place(runtime)
    name = manager.name(pid)
    monkeypatch.setattr(settings, "chat_place_cpus", Decimal(0))
    assert (await manager.ensure_on(pid)).status == "ready"
    assert docker.containers[name]["HostConfig"]["NanoCpus"] == 0
    monkeypatch.setattr(settings, "chat_place_cpus", Decimal("2"))
    docker.calls.clear()
    await manager.reconcile()
    await manager.ensure_on(pid)
    assert (await row(pid)).state == "on" and docker.status(name) == "running"
    assert not any(c[0] in ("stop", "rm", "run") for c in docker.calls)
    await manager.turn_off(pid)
    docker.calls.clear()
    assert (await manager.ensure_on(pid)).status == "ready"
    assert ["rm", "-f", name] in docker.calls
    assert docker.containers[name]["HostConfig"]["NanoCpus"] == 2_000_000_000


async def test_a_computer_made_with_a_cpu_limit_is_renewed_when_the_limit_goes_back_to_no_limit(rig, monkeypatch):
    manager, docker, runtime = rig
    pid = await make_place(runtime)
    name = manager.name(pid)
    monkeypatch.setattr(settings, "chat_place_cpus", Decimal("2"))
    assert (await manager.ensure_on(pid)).status == "ready"
    assert docker.containers[name]["HostConfig"]["NanoCpus"] == 2_000_000_000
    monkeypatch.setattr(settings, "chat_place_cpus", Decimal(0))
    docker.calls.clear()
    await manager.reconcile()
    await manager.ensure_on(pid)
    assert (await row(pid)).state == "on" and docker.status(name) == "running"
    assert not any(c[0] in ("stop", "rm", "run") for c in docker.calls)
    assert docker.containers[name]["HostConfig"]["NanoCpus"] == 2_000_000_000
    await manager.turn_off(pid)
    docker.calls.clear()
    assert (await manager.ensure_on(pid)).status == "ready"
    assert ["rm", "-f", name] in docker.calls
    assert docker.containers[name]["HostConfig"]["NanoCpus"] == 0


async def test_a_machine_that_cannot_limit_swap_still_gets_its_places(rig):
    """Some Linux kernels know no limit for swap: Docker then says -1 whatever was asked."""
    manager, docker, runtime = rig
    docker.swap_limit = "false"
    pid = await make_place(runtime)
    name = manager.name(pid)
    assert (await manager.ensure_on(pid)).status == "ready"
    assert docker.containers[name]["HostConfig"]["MemorySwap"] == -1
    await manager.reconcile()
    assert (await row(pid)).state == "on"
    await manager.turn_off(pid)
    docker.calls.clear()
    assert (await manager.ensure_on(pid)).status == "ready"
    assert not any(c[0] in ("run", "rm") for c in docker.calls)  # nothing to renew
    assert sum(c[0] == "info" for c in docker.calls) == 0  # asked once


#: What `docker info` prints when the daemon or the proxy before it does not
#: answer: an empty version, "false" and exit code 0 (measured, CLI 29.2.1).
NO_ANSWER = [(0, " false\n"), (1, "29.8.2 false\n"), (1, "", "no answer"), (0, ""), (0, "29.8.2 maybe\n"), (0, "29.8.2 true\n")]


@pytest.mark.parametrize("info", NO_ANSWER)
async def test_no_swap_limit_is_refused_unless_docker_says_it_has_none(rig, info):
    manager, docker, runtime = rig
    pid = await make_place(runtime)
    docker.info = info
    docker.after_run = lambda doc: doc["HostConfig"].update(MemorySwap=-1)
    assert (await manager.ensure_on(pid)).status != "ready"


@pytest.mark.parametrize("info", NO_ANSWER[:-1])
async def test_a_running_place_is_not_stopped_while_docker_does_not_say(rig, info):
    manager, docker, runtime = rig
    docker.swap_limit = "false"
    pid = await make_place(runtime)
    name = manager.name(pid)
    assert (await manager.ensure_on(pid)).status == "ready"
    manager._swap_limited = None  # the backend was restarted
    docker.info = info
    docker.calls.clear()
    await manager.reconcile()
    assert (await row(pid)).state == "on" and docker.status(name) == "running"
    assert not any(c[0] in ("stop", "rm") for c in docker.calls)
    docker.info = None  # it answers again: asked anew, and the place goes on
    await manager.reconcile()
    assert (await row(pid)).state == "on" and manager._swap_limited is False


async def test_a_machine_that_limits_swap_is_never_asked(rig):
    manager, docker, runtime = rig
    await manager.ensure_on(await make_place(runtime))
    await manager.reconcile()
    assert not any(c[0] == "info" for c in docker.calls)


@pytest.mark.parametrize("swap", [0, None, 2 * MEMORY_LIMIT_BYTES, MEMORY_LIMIT_BYTES - 1, "-1", True])
@pytest.mark.parametrize("previous", [False, True])
def test_a_machine_without_a_swap_limit_opens_only_that_one_value(swap, previous):
    t = _template()
    doc = _made(t)
    doc["HostConfig"]["MemorySwap"] = swap
    assert "memory_swap" in check_place_inspect(doc, t, IMAGE_ID, previous=previous, swap_limited=False)


def test_the_memory_text_tells_the_real_number():
    for mb, text in ((1024, "1 GB"), (1536, "1.5 GB"), (2048, "2 GB"), (4096, "4 GB"),
                     (1025, "1025 MB"), (65536, "64 GB")):
        assert memory_text(mb) == text, mb


def test_chat_place_memory_setting_reaches_backend_and_worker():
    from pathlib import Path

    import yaml

    repo = Path(__file__).resolve().parents[2]
    compose = yaml.safe_load((repo / "docker-compose.yml").read_text(encoding="utf-8"))
    for service in ("backend", "mc-worker"):
        assert compose["services"][service]["environment"]["CHAT_PLACE_MEMORY_MB"] == \
            "${CHAT_PLACE_MEMORY_MB-1536}"
    example = (repo / ".env.example").read_text(encoding="utf-8")
    assert "CHAT_PLACE_MEMORY_MB" in example


def test_chat_place_cpus_setting_reaches_backend_and_worker():
    from pathlib import Path

    import yaml

    repo = Path(__file__).resolve().parents[2]
    compose = yaml.safe_load((repo / "docker-compose.yml").read_text(encoding="utf-8"))
    for service in ("backend", "mc-worker"):
        assert compose["services"][service]["environment"]["CHAT_PLACE_CPUS"] == "${CHAT_PLACE_CPUS:-}"
    example = (repo / ".env.example").read_text(encoding="utf-8")
    assert "CHAT_PLACE_CPUS" in example


def test_the_place_check_module_names_no_other_limits():
    """One source: places.py takes the limits from the template only."""
    import inspect

    assert "1024 ** 3" not in inspect.getsource(places)
    assert place_template.PIDS_LIMIT == PIDS_LIMIT


def test_other_netlink_protocols_say_not_supported_not_forbidden():
    """A refused audit socket with EPERM made useradd stop ("Cannot open audit
    interface - aborting"), so `mc install` of any package that makes a system
    user failed. EAFNOSUPPORT is what a kernel without that protocol says:
    useradd goes on, and nf_tables stays closed all the same."""
    profile = json.loads(SECCOMP_PROFILE.read_text())
    errno = [r for r in profile["syscalls"] if r["names"] == ["socket"] and r["action"] == "SCMP_ACT_ERRNO"]
    assert len(errno) == 1, errno
    rule = errno[0]
    assert rule["errnoRet"] == 97  # EAFNOSUPPORT
    args = sorted(rule["args"], key=lambda a: a["index"])
    assert args == [{"index": 0, "value": 16, "op": "SCMP_CMP_EQ"},
                    {"index": 2, "value": 0, "op": "SCMP_CMP_NE"}], args
