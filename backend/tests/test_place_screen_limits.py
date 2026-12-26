"""ADR-122 §2, §3, §6: a place's new limits, its seccomp profile, the check of
a running place, and the start of the screen keeper (bauplan B2)."""
from __future__ import annotations

import copy
import json

import fakeredis.aioredis
import pytest

from app.services import place_template, places
from app.services.place_template import (MEMORY_LIMIT_BYTES, PIDS_LIMIT, PREVIOUS_LIMITS, SECCOMP_PROFILE, Template,
                                         check_place_inspect, place_env, seccomp_profile)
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


def test_a_new_place_passes_its_own_check():
    t = _template()
    assert check_place_inspect(_made(t), t, IMAGE_ID) == []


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
    ("no profile (Docker's own default)", _set_seccomp(None), "seccomp_profile_not_the_template"),
    ("Docker's default without the four calls", _set_seccomp(_dockers_default), "seccomp_profile_not_the_template"),
    ("a wider profile", _set_seccomp(_wider), "seccomp_profile_not_the_template"),
    ("a profile that is not JSON", _set_seccomp("/etc/x.json"), "seccomp_profile_not_the_template"),
    ("unconfined", _set_seccomp("unconfined"), "security_profile_unconfined"),
    ("hidden swap", _set("MemorySwap", 2 * MEMORY_LIMIT_BYTES), "memory_swap"),
    ("unlimited swap", _set("MemorySwap", -1), "memory_swap"),
    ("old memory", _set("Memory", GIB), "memory_limit"),
    ("old process limit", _set("PidsLimit", 512), "pids_limit"),
], ids=lambda case: case[0])
def deviation(request):
    return request.param


def test_each_deviation_is_caught_at_a_start(deviation):
    _, change, code = deviation
    t = _template()
    doc = _made(t)
    change(doc)
    assert code in check_place_inspect(doc, t, IMAGE_ID)


def test_while_it_runs_only_the_whole_old_shape_is_accepted(deviation):
    """``previous`` accepts a container made before ADR-122 as a whole, never
    one wrong value of the new shape (a wrong profile with new limits)."""
    _, change, code = deviation
    t = _template()
    doc = _made(t)
    change(doc)
    assert code in check_place_inspect(doc, t, IMAGE_ID, previous=True)


def test_a_place_made_before_runs_on_but_is_made_new_at_a_start():
    t = _template()
    old = _made_before(t)
    assert check_place_inspect(old, t, IMAGE_ID, previous=True) == []
    assert {"memory_limit", "pids_limit", "seccomp_profile_not_the_template", "memory_swap"} <= set(
        check_place_inspect(old, t, IMAGE_ID))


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
