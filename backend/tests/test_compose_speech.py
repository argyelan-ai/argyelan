"""The speech service and its loader in docker-compose.yml.

Each behind its own profile; the loader has the internet and nothing else, the
service has the models and no way out. Without a profile an installation gets
no container, no network and no download from this.
"""
from __future__ import annotations

import ipaddress
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
SERVICES = COMPOSE["services"]
SPEECH, LOADER = SERVICES["speech"], SERVICES["speech-loader"]
NET, MODELS = "speech-net", "mc-speech-models"


def _networks(service: dict) -> set[str]:
    return set(service.get("networks") or ["default"])


def test_each_has_its_own_profile():
    assert SPEECH["profiles"] == ["speech"]
    assert LOADER["profiles"] == ["speech-load"]


def test_nothing_without_the_profile_touches_the_network():
    # Compose makes a network when a started service names it. The backend is
    # connected later, so an update cannot fail on an occupied range.
    assert {n for n, s in SERVICES.items() if NET in _networks(s)} == {"speech"}
    assert not any("speech" in str(s.get("depends_on", "")) for s in SERVICES.values())


def test_the_service_has_no_way_out():
    assert _networks(SPEECH) == {NET} and "network_mode" not in SPEECH
    net = COMPOSE["networks"][NET]
    assert net["internal"] is True and "name" not in net
    # `internal` alone leaves the machine itself open: it has the first address
    # of the range, and whatever listens there on all addresses answers.
    assert net["driver_opts"] == {"com.docker.network.bridge.inhibit_ipv4": "true"}
    assert "ports" not in SPEECH and "extra_hosts" not in SPEECH


def test_its_range_is_fixed_and_free():
    ranges = [(name, ipaddress.ip_network(c["subnet"])) for name, net in COMPOSE["networks"].items()
              for c in ((net or {}).get("ipam") or {}).get("config", [])]
    mine = dict(ranges)[NET]
    assert mine == ipaddress.ip_network("172.30.96.0/28")
    assert not [n for n, other in ranges if n != NET and other.overlaps(mine)]


def test_nothing_that_writes_the_agents_file_names_that_network():
    writers = [REPO_ROOT / "backend/app/services/compose_renderer.py", REPO_ROOT / "backend/app/services/sealed_workloads.py"]
    writers += sorted((REPO_ROOT / "docker").glob("*agents*.yml*"))
    assert len(writers) > 2
    assert [p.name for p in writers if NET in p.read_text(encoding="utf-8")] == []


def test_the_loader_is_the_running_backend_and_is_never_fetched():
    assert LOADER["image"] == "${SPEECH_LOADER_IMAGE:-" + SERVICES["backend"]["image"] + "}"
    assert LOADER["pull_policy"] == "never" and "build" not in LOADER
    assert LOADER["entrypoint"] == ["python", "-m", "app.services.speech_loader"]


def test_the_loader_runs_once_beside_nothing_of_ours():
    assert LOADER["network_mode"] == "bridge" and "networks" not in LOADER
    assert LOADER["restart"] == "no"


@pytest.mark.parametrize("service", [SPEECH, LOADER], ids=["speech", "speech-loader"])
def test_no_rights_no_folder_no_secret(service):
    assert service["cap_drop"] == ["ALL"] and "cap_add" not in service and "privileged" not in service
    assert service["security_opt"] == ["no-new-privileges:true"]
    assert service["read_only"] is True and service["init"] is True
    assert service["pids_limit"] and service["mem_limit"]
    # Docker refuses to start a container that wants more CPUs than there are.
    assert "cpus" not in service
    assert "env_file" not in service and "container_name" not in service
    assert [str(v).split(":")[0] for v in service["volumes"]] == [MODELS]


def test_who_they_run_as_and_with_how_much_memory():
    # Without capabilities only the owner of the volume, uid 0, can write it.
    assert LOADER["user"] == "0"
    # The image of the service names its own user (10001); nothing overrides it.
    assert "user" not in SPEECH
    assert SPEECH["mem_limit"] == "4g"  # measured peak with the large model: 3.2 GB


def test_only_the_loader_writes_the_models():
    mounts = {n: [v for v in s.get("volumes") or [] if str(v).startswith(MODELS)] for n, s in SERVICES.items()}
    assert {n: v for n, v in mounts.items() if v} == {
        "backend": [f"{MODELS}:/run/mc-speech-models:ro"],
        "speech": [f"{MODELS}:/models:ro"],
        "speech-loader": [f"{MODELS}:/models"],
    }
    assert MODELS in COMPOSE["volumes"]


def test_the_environment_names_the_size_and_nothing_private():
    assert LOADER["environment"] == {"PYTHONDONTWRITEBYTECODE": "1", "SPEECH_MODEL_SET": "${SPEECH_MODEL_SET:-small}"}
    assert "environment" not in SPEECH


@pytest.mark.skipif(shutil.which("docker") is None, reason="needs the docker compose command")
def test_compose_itself_starts_nothing_of_it_without_a_profile(tmp_path):
    shutil.copy(REPO_ROOT / "docker-compose.yml", tmp_path)
    (tmp_path / ".env").write_text("QDRANT_API_KEY=x\n")

    def config(*profiles: str) -> dict:
        flags = [x for p in profiles for x in ("--profile", p)]
        env = {k: v for k, v in os.environ.items() if not k.startswith(("COMPOSE_", "SPEECH_", "MC_"))}
        out = subprocess.run(["docker", "compose", "-p", "argt-speech-config", *flags, "config", "--format", "json"],
                             cwd=tmp_path, env=env, capture_output=True, text=True)
        if out.returncode and "not a docker command" in out.stderr:
            pytest.skip("no compose plugin")
        assert out.returncode == 0, out.stderr
        return json.loads(out.stdout)

    plain = config()
    assert not {"speech", "speech-loader"} & set(plain["services"]) and NET not in plain["networks"]
    assert {"speech"} <= set(config("speech")["services"]) and NET in config("speech")["networks"]
    loading = config("speech-load")
    assert "speech-loader" in loading["services"] and NET not in loading["networks"]
