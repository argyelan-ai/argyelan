"""The container of a chat's place, and the check from outside (ADR-121 §4, §6, §7).

Pure: :class:`Template` turns a place into its ``docker run`` arguments and the
mounts Docker must report for it; :func:`check_place_inspect` compares a
``docker inspect`` document with that template. Both read the same
:meth:`Template.mounts`, so what is made and what is checked cannot drift.

No secret is ever part of a template: the two credential variables carry the
guard's placeholder, which the guard drops (``egress_proxy/headers.py``).
"""
from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping

from app.config import (CHAT_PLACE_CPUS_MIN, CHAT_PLACE_MEMORY_MB_DEFAULT, CHAT_PLACE_MEMORY_MB_MAX,
                        CHAT_PLACE_MEMORY_MB_MIN, settings)
from app.egress_proxy.binding import PLACEHOLDER_TOKEN
from app.services.harness_compat import OMP_STREAM_IDLE_TIMEOUT_ENV
from app.services.sealed_workloads import is_credential_name

#: The five the image's root needs for MC's own ``docker exec -u 0`` (§6, §8);
#: the agent user holds none of them.
CAPABILITIES = ("CHOWN", "DAC_OVERRIDE", "FOWNER", "SETGID", "SETUID")
#: ADR-122 §6. A browser tab takes about 15 threads: at 512 the process limit
#: ended omp at about 22 tabs (measured), long before the memory did.
PIDS_LIMIT = 2048
#: Far below the default (1024): a place may use what is free, MC goes first.
CPU_SHARES = 128
#: ADR-122 §6: the smallest CPU limit a place may have, in nanoseconds.
CPU_LIMIT_NANOS_MIN = int(CHAT_PLACE_CPUS_MIN * 1_000_000_000)
#: ADR-122 §6. Default memory of a place (CHAT_PLACE_MEMORY_MB; measured: omp
#: idle 0.2-0.24 GiB; screen, browser and one page about 0.6 GiB, while omp
#: works in it up to 0.83 GiB).
MEMORY_LIMIT_BYTES = CHAT_PLACE_MEMORY_MB_DEFAULT * 1024 ** 2
#: Memory plus swap = memory: no hidden second amount of swap (without it
#: Docker gives as much swap again).
MEMORY_SWAP_BYTES = MEMORY_LIMIT_BYTES
MEMORY_LIMIT_BYTES_MIN = CHAT_PLACE_MEMORY_MB_MIN * 1024 ** 2
MEMORY_LIMIT_BYTES_MAX = CHAT_PLACE_MEMORY_MB_MAX * 1024 ** 2
#: Docker's default seccomp profile plus what Chromium's sandbox needs
#: (ADR-122 §3). The Docker CLI reads the file and sends its content; inspect
#: shows it again as ``seccomp=<json>``.
SECCOMP_PROFILE = Path(__file__).with_name("place_seccomp.json")
#: What a place was made with before ADR-122. Such a container stays valid
#: while it runs (a turn may be running in it) and is made new at its next
#: start; nothing renews a running place.
PREVIOUS_LIMITS = {"memory": 1024 ** 3, "pids": 512}
PREVIOUS_SWAP_BYTES = 2 * PREVIOUS_LIMITS["memory"]
#: The screen (ADR-122 §2): its keeper and the watching helper run as this
#: user of the image, never as the agent.
SCREEN_USER = "screen"
SCREEN_KEEPER = "place-screen-keeper"
ENTRYPOINT = "/usr/local/bin/place-entrypoint"
SOCKETS_VOLUME = "mc-place-sockets"
SOCKET_DIR = "/run/mc"
WORK_TARGET = "/workspace"
FILES_TARGET = "/workspace/files"
#: The copy of the chat's GitHub project (ADR-124): the agent works in it.
PROJECT_TARGET = f"{WORK_TARGET}/project"
#: omp's sessions folder: the chat daemon's pointer, state mirror, journal and
#: omp's own session files all live below it, so the session outlives a renewal.
SESSIONS_TARGET = "/home/agent/.omp/profiles/mc-agent/agent/sessions"
KEY_TARGET = "/run/mc-keys/github"
FORWARDER = "http://127.0.0.1:18080"
NO_PROXY = "127.0.0.1,localhost"


#: The most pictures omp sends with one request; it drops the oldest beyond it.
#: A chat resends its history, and the guard refuses a request that is too big
#: (``place_policy``) or has too many pictures or pixels (``body_filters``):
#: above its limits a chat would be refused for good, its plain words too.
#: omp's own default here is 200.
IMAGE_BUDGET = 20
#: What omp 18.14.2 makes of a picture the agent reads, at most (measured with
#: pure noise, 4032x3024: 499,090 bytes at 1568x1176; a photo: 74 KB).
OMP_PICTURE_BYTES = 500_000
OMP_PICTURE_SIDE = 2000


#: The agent works in the project's folder. Its file tools reach the working
#: folder of the session and what ``MC_DELIVERABLES_DIR`` names, nothing else
#: (``acp_client.deliverables_roots``): without it they could neither write to
#: ``/workspace/files``, the chat's Files page, nor read what a person attached.
#: Git refuses a repository that belongs to another user, and the copy's owner
#: is a number MC wrote down (``places.PLACE_UID``), not one the image promises.
_PROJECT_ENV = {"OMP_DEFAULT_CWD": PROJECT_TARGET, "MC_DELIVERABLES_DIR": WORK_TARGET, "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "safe.directory", "GIT_CONFIG_VALUE_0": PROJECT_TARGET}


def memory_limit_bytes() -> int:
    """The memory limit of a new place, from CHAT_PLACE_MEMORY_MB."""
    return settings.chat_place_memory_mb * 1024 ** 2


def cpus_text(cpus: Decimal | None = None) -> str:
    """The ``--cpus`` text of a new place, or empty for no limit."""
    cpus = settings.chat_place_cpus if cpus is None else cpus
    return "" if not cpus else format(cpus.normalize(), "f")


def cpus_nanos(cpus: Decimal | None = None) -> int:
    """Docker's NanoCpus for the ``--cpus`` text: the CLI reads it as float64
    and truncates to nanoseconds (the same arithmetic as Python's float)."""
    text = cpus_text(cpus)
    return 0 if not text else int(float(text) * 1_000_000_000)


def memory_text(mb: int | None = None) -> str:
    """What the agent is told about its place's memory: exact in GB when it is
    a whole or half GB, else the exact MB."""
    mb = settings.chat_place_memory_mb if mb is None else mb
    if mb % 512 == 0:
        return f"{mb / 1024:g} GB"
    return f"{mb} MB"


def place_env(model_id: str, extra: Mapping[str, str] | None = None, *, project: bool = False) -> dict[str, str]:
    """The container's environment. The proxy variables are here and not only
    in the entrypoint: a ``docker exec`` does not see what PID 1 exported.
    ``project``: the chat works on a GitHub project, or did."""
    return {
        **(extra or {}),
        "MC_API_URL": f"{FORWARDER}/mc",
        "OPENAI_BASE_URL": f"{FORWARDER}/model/v1",
        "OPENAI_MODEL": model_id,
        "MC_AGENT_TOKEN": PLACEHOLDER_TOKEN,
        "OPENAI_API_KEY": PLACEHOLDER_TOKEN,
        "OMP_DRIVER": "acp",
        # As every omp agent (``compose_renderer._agent_env_overrides``): without
        # it the daemon asks before each command, and the first one waits for good.
        "OMP_ACP_PERMISSIONS": "yolo",
        **OMP_STREAM_IDLE_TIMEOUT_ENV,
        "OMP_IMAGE_COUNT_BUDGET": str(IMAGE_BUDGET),
        "MC_PLACE_MEMORY_MB": str(settings.chat_place_memory_mb),
        "MC_PLACE_MEMORY": memory_text(settings.chat_place_memory_mb),
        "OMP_DEFAULT_CWD": WORK_TARGET,
        "AGENT_NAME": "place",
        "HTTPS_PROXY": FORWARDER, "HTTP_PROXY": FORWARDER,
        "https_proxy": FORWARDER, "http_proxy": FORWARDER,
        "NO_PROXY": NO_PROXY, "no_proxy": NO_PROXY,
        "NODE_USE_ENV_PROXY": "1",
        "MC_PLACE": "1",  # the sudo/apt wrapper sends installs to `mc install` only here
        **(_PROJECT_ENV if project else {}),
    }


@dataclass(frozen=True)
class Template:
    place_id: uuid.UUID
    name: str
    image: str
    folder: str  # the place's host folder: work, omp and files below it
    key_file: str | None  # the GitHub key on the host, only while switched on
    env: Mapping[str, str] = field(default_factory=dict)
    label: str = "mc.place"
    extra_labels: tuple[str, ...] = ()
    sockets_volume: str = SOCKETS_VOLUME
    memory_bytes: int = field(default_factory=memory_limit_bytes)
    cpus: Decimal = field(default_factory=lambda: settings.chat_place_cpus)

    @property
    def cpus_nanos(self) -> int:
        return cpus_nanos(self.cpus)

    def mounts(self) -> list[dict[str, Any]]:
        """``HostConfig.Mounts`` as Docker reports it for this place."""
        mounts: list[dict[str, Any]] = [
            {"Type": "bind", "Source": f"{self.folder}/work", "Target": WORK_TARGET, "ReadOnly": False},
            {"Type": "bind", "Source": f"{self.folder}/omp", "Target": SESSIONS_TARGET, "ReadOnly": False},
            {"Type": "bind", "Source": f"{self.folder}/files", "Target": FILES_TARGET, "ReadOnly": False},
            {"Type": "volume", "Source": self.sockets_volume, "Target": SOCKET_DIR, "ReadOnly": True,
             "Subpath": str(self.place_id)},
        ]
        if self.key_file:
            mounts.append({"Type": "bind", "Source": self.key_file, "Target": KEY_TARGET, "ReadOnly": True})
        return mounts

    def run_args(self) -> list[str]:
        args = ["run", "-d", "--name", self.name, "--label", f"{self.label}={self.place_id}"]
        for extra in self.extra_labels:
            args += ["--label", extra]
        args += ["--network", "none", "--cap-drop", "ALL"]
        for cap in CAPABILITIES:
            args += ["--cap-add", cap]
        args += ["--security-opt", "no-new-privileges", "--security-opt", f"seccomp={SECCOMP_PROFILE}",
                 "--pids-limit", str(PIDS_LIMIT), "--memory", str(self.memory_bytes),
                 "--memory-swap", str(self.memory_bytes), "--cpu-shares", str(CPU_SHARES)]
        if cpus := cpus_text(self.cpus):
            args += ["--cpus", cpus]
        args += ["--restart", "no", "--entrypoint", ENTRYPOINT]
        for m in self.mounts():
            spec = f"type={m['Type']},src={m['Source']},dst={m['Target']}"
            if m.get("Subpath"):
                spec += f",volume-subpath={m['Subpath']}"
            if m["ReadOnly"]:
                spec += ",readonly"
            args += ["--mount", spec]
        for key in sorted(self.env):
            args += ["-e", f"{key}={self.env[key]}"]
        return args + [self.image]


def _mount_key(m: Mapping[str, Any]) -> tuple:
    subpath = m.get("Subpath") or (m.get("VolumeOptions") or {}).get("Subpath")
    return (m.get("Type"), m.get("Source"), m.get("Target"), bool(m.get("ReadOnly")), subpath or None)


@lru_cache(maxsize=1)
def seccomp_profile() -> dict:
    return json.loads(SECCOMP_PROFILE.read_text(encoding="utf-8"))


def _seccomp_of(opts: list[str]) -> list[Any]:
    """Every seccomp profile in ``SecurityOpt``, parsed (None: not JSON)."""
    found = []
    for o in opts:
        key, sep, value = o.partition("=") if "=" in o else o.partition(":")
        if key == "seccomp" and sep:
            try:
                found.append(json.loads(value))
            except ValueError:
                found.append(None)
    return found


def _swap_is_memory(swap: Any, memory: int, limited: bool) -> bool:
    """No hidden second amount of memory. On a machine whose kernel knows no
    limit for swap Docker reports -1 whatever was asked: only that is let
    through there, and only when Docker itself says so."""
    if type(swap) is not int:
        return False
    return swap == memory or (not limited and swap == -1)


def check_place_inspect(doc: Mapping[str, Any], t: Template, image_id: str | None, *,
                        previous: bool = False, swap_limited: bool = True) -> list[str]:
    """Every way ``doc`` (one ``docker inspect`` object) differs from ``t``.
    Empty = the place is as made. ``image_id`` None skips the image check.
    ``previous``: a place that runs may also have the limits it was made with
    before ADR-122 (:data:`PREVIOUS_LIMITS`, Docker's own seccomp profile); a
    start is always checked without it, so such a place is made new then."""
    v: list[str] = []
    host = doc.get("HostConfig") or {}
    config = doc.get("Config") or {}
    networks = (doc.get("NetworkSettings") or {}).get("Networks") or {}
    if set(networks) != {"none"}:
        v.append("networks_not_exactly_none")  # NetworkMode can lie (ADR-114)
    if host.get("NetworkMode") != "none":
        v.append("network_mode_not_none")
    if "ALL" not in [c.upper().removeprefix("CAP_") for c in host.get("CapDrop") or []]:
        v.append("cap_drop_not_all")
    if sorted(c.upper().removeprefix("CAP_") for c in host.get("CapAdd") or []) != list(CAPABILITIES):
        v.append("cap_add_not_the_five")
    if host.get("Privileged"):
        v.append("privileged")
    opts = host.get("SecurityOpt") or []
    if not any(o.replace("=", ":") in ("no-new-privileges", "no-new-privileges:true") for o in opts):
        v.append("no_new_privileges_missing")
    if any("unconfined" in o or o.replace("=", ":").startswith("label:disable") for o in opts):
        v.append("security_profile_unconfined")
    profiles = _seccomp_of(opts)
    memory = host.get("Memory")
    swap = host.get("MemorySwap")
    old = previous and host.get("PidsLimit") == PREVIOUS_LIMITS["pids"] \
        and memory == PREVIOUS_LIMITS["memory"] and swap == PREVIOUS_SWAP_BYTES and not profiles
    if not old:
        if profiles != [seccomp_profile()]:
            v.append("seccomp_profile_not_the_template")
        if host.get("PidsLimit") != PIDS_LIMIT:
            v.append("pids_limit")
        if previous:
            # A running place may have been made with any allowed limit; the
            # next start compares it strictly with CHAT_PLACE_MEMORY_MB.
            if not isinstance(memory, int) or isinstance(memory, bool) \
                    or not MEMORY_LIMIT_BYTES_MIN <= memory <= MEMORY_LIMIT_BYTES_MAX:
                v.append("memory_limit")
            if memory is None or not _swap_is_memory(swap, memory, swap_limited):
                v.append("memory_swap")
        else:
            if memory != t.memory_bytes:
                v.append("memory_limit")
            if not _swap_is_memory(swap, t.memory_bytes, swap_limited):
                v.append("memory_swap")
    cpus = host.get("NanoCpus")
    if previous:
        if type(cpus) is not int or not (cpus == 0 or cpus >= CPU_LIMIT_NANOS_MIN):
            v.append("cpu_limit")
    elif type(cpus) is not int or cpus != t.cpus_nanos:
        v.append("cpu_limit")
    if host.get("CpuShares") != CPU_SHARES:
        v.append("cpu_shares")
    if (host.get("RestartPolicy") or {}).get("Name") not in ("no", ""):
        v.append("restart_policy")
    for key, bad in (("PidMode", "pid_mode_set"), ("UsernsMode", "userns_mode_set"),
                     ("Devices", "devices_present"), ("ExtraHosts", "extra_hosts_present"),
                     ("Binds", "binds_present"), ("VolumesFrom", "volumes_from_present")):
        if host.get(key):
            v.append(bad)
    if host.get("IpcMode") in ("host",) or str(host.get("IpcMode") or "").startswith("container:"):
        v.append("ipc_shared")
    if sorted(map(_mount_key, host.get("Mounts") or []), key=repr) != sorted(map(_mount_key, t.mounts()), key=repr):
        v.append("mounts_not_the_template")
    wanted = {(m["Target"], not m["ReadOnly"]) for m in t.mounts()}
    seen = {(m.get("Destination"), bool(m.get("RW"))) for m in doc.get("Mounts") or []}
    if seen != wanted:
        v.append("mounts_seen_not_the_template")
    if image_id is not None and doc.get("Image") != image_id:
        v.append("image_not_the_template")
    if (config.get("Labels") or {}).get(t.label) != str(t.place_id):
        v.append("label_missing")
    user = str(config.get("User") or "")
    if user in ("", "root") or user.split(":", 1)[0] in ("0", "root"):
        v.append("user_root")
    if list(config.get("Entrypoint") or []) != [ENTRYPOINT]:
        v.append("entrypoint_not_the_template")
    for entry in config.get("Env") or []:
        key, _, value = entry.partition("=")
        if is_credential_name(key) and value != PLACEHOLDER_TOKEN:
            v.append(f"credential_in_environment:{key}")
    return sorted(set(v))
