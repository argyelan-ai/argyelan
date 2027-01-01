"""Linux wake helper (compose service `wake-helper`) and shared WoL protocol.

The Mac launchd watcher and the Linux compose service read the same request
files and must agree on the packet and request shape. These tests pin the
shared protocol, the helper's file handling, the real UDP send on loopback,
and the compose service's narrow rights. No real box is woken: MACs are
documentation values, IPs are RFC 5737 placeholders.
"""
from __future__ import annotations

import json
import os
import socket
import sys
import time
from pathlib import Path

import yaml

import pytest

from app.services import wake_helper, wol

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
_MAC = "00:00:5E:00:53:01"


def _packet() -> bytes:
    return b"\xff" * 6 + bytes.fromhex("00005e005301") * 16


def _request(wake_dir: Path, slug: str = "box", age_s: float = 0, **fields) -> Path:
    wake_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "slug": slug,
        "mac": _MAC,
        "ip": "192.0.2.20",
        "broadcast": "192.0.2.255",
        "requested_at": "2026-12-31T00:00:00+00:00",
    }
    payload.update(fields)
    req = wake_dir / f"{slug}.request.json"
    req.write_text(json.dumps(payload), encoding="utf-8")
    if age_s:
        at = time.time() - age_s
        os.utime(req, (at, at))
    return req


def _recorder(result=None):
    calls = []

    def send(packet: bytes, addresses: list[str]):
        calls.append((packet, list(addresses)))
        if result is not None:
            return result([*addresses])
        return {"sent": list(addresses), "failed": []}

    return calls, send


# ── shared packet / request protocol ────────────────────────────────────────


def test_magic_packet_is_six_ff_and_sixteen_mac_copies():
    assert wol.build_magic_packet(_MAC) == _packet()
    assert wol.build_magic_packet("00-00-5e-00-53-01") == _packet()


def test_magic_packet_rejects_a_malformed_mac():
    for bad in ("", "00:00:5E:00:53", "zz:00:5E:00:53:01"):
        try:
            wol.build_magic_packet(bad)
        except ValueError:
            pass
        else:  # pragma: no cover - the assertion message is the failure
            raise AssertionError(f"accepted {bad!r}")


def test_broadcast_targets_limited_and_request_broadcast():
    assert wol.broadcast_targets("192.0.2.255") == ["255.255.255.255", "192.0.2.255"]
    # Limited broadcast twice is one target; an invalid value is not sent to.
    assert wol.broadcast_targets("255.255.255.255") == ["255.255.255.255"]
    assert wol.broadcast_targets("not-an-address") == ["255.255.255.255"]


def test_shared_parser_reads_the_request_and_rejects_malformed(tmp_path):
    req = _request(tmp_path, slug="box")
    parsed = wol.parse_request(req)
    assert parsed == {
        "slug": "box", "mac": _MAC, "ip": "192.0.2.20", "broadcast": "192.0.2.255",
    }
    bad = tmp_path / "bad.request.json"
    bad.write_text("{not json", encoding="utf-8")
    try:
        wol.parse_request(bad)
    except ValueError:
        pass
    else:  # pragma: no cover
        raise AssertionError("malformed JSON was accepted")
    bad_mac = tmp_path / "bad-mac.request.json"
    bad_mac.write_text(json.dumps({"slug": "x", "mac": "nope"}), encoding="utf-8")
    try:
        wol.parse_request(bad_mac)
    except ValueError:
        pass
    else:  # pragma: no cover
        raise AssertionError("bad MAC was accepted")


# ── packet on a real UDP socket ─────────────────────────────────────────────


def test_packet_arrives_on_a_real_udp_listener_on_loopback():
    listener = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    listener.bind(("127.0.0.1", 0))
    listener.settimeout(2)
    try:
        port = listener.getsockname()[1]
        wol.send_udp_packet(_packet(), ["127.0.0.1"], port=port)
        data, _addr = listener.recvfrom(2048)
    finally:
        listener.close()
    assert data == _packet()


def test_send_uses_both_broadcast_addresses_on_port_9():
    sent = []

    class FakeSocket:
        def setsockopt(self, level, opt, value):
            self.sockopt = (level, opt, value)

        def sendto(self, payload, target):
            sent.append((payload, target))

        def close(self):
            sent.append(("closed", None))

    sock = FakeSocket()
    packet = _packet()
    addresses = wol.broadcast_targets("192.0.2.255")
    result = wol.send_udp_packet(packet, addresses, port=wol.WOL_PORT, sock=sock)
    assert sent[:2] == [
        (packet, ("255.255.255.255", 9)),
        (packet, ("192.0.2.255", 9)),
    ]
    assert result == {"sent": ["255.255.255.255", "192.0.2.255"], "failed": []}
    assert sock.sockopt == (socket.SOL_SOCKET, socket.SO_BROADCAST, 1)


def test_one_failing_address_does_not_stop_the_others():
    sent = []

    class FakeSocket:
        def setsockopt(self, level, opt, value):
            pass

        def sendto(self, payload, target):
            sent.append(target)
            if target[0] == "255.255.255.255":
                raise OSError("network unreachable")

        def close(self):
            pass

    result = wol.send_udp_packet(_packet(), ["255.255.255.255", "192.0.2.255"], sock=FakeSocket())
    assert sent == [("255.255.255.255", 9), ("192.0.2.255", 9)]
    assert result["sent"] == ["192.0.2.255"]
    assert result["failed"] and "255.255.255.255" in result["failed"][0]


def test_helper_counts_a_request_sent_when_one_address_worked(tmp_path):
    wake_dir = tmp_path / "wake-requests"
    req = _request(wake_dir)
    calls, send = _recorder(lambda addrs: {"sent": addrs[1:], "failed": [f"{addrs[0]}: refused"]})
    wake_helper.run_once(wake_dir, send=send, local_broadcasts=[])
    assert len(calls) == 1
    assert not req.exists()
    status = json.loads((wake_dir / "box.status.json").read_text(encoding="utf-8"))
    assert status["ok"] is True
    assert "failed" in status["detail"] and "255.255.255.255" in status["detail"]


def test_helper_reports_failure_when_no_address_worked(tmp_path):
    wake_dir = tmp_path / "wake-requests"
    req = _request(wake_dir)
    calls, send = _recorder(lambda addrs: {"sent": [], "failed": [f"{a}: refused" for a in addrs]})
    wake_helper.run_once(wake_dir, send=send, local_broadcasts=[])
    assert len(calls) == 1 and not req.exists()
    status = json.loads((wake_dir / "box.status.json").read_text(encoding="utf-8"))
    assert status["ok"] is False and "send failed" in status["detail"]


def test_interface_broadcast_computes_from_address_and_netmask(monkeypatch):
    requests = []
    responses = {
        0x8915: b"\x00" * 20 + socket.inet_aton("192.0.2.10") + b"\x00" * 12,
        0x891B: b"\x00" * 20 + socket.inet_aton("255.255.255.0") + b"\x00" * 12,
    }

    class FakeSock:
        def fileno(self):
            return 7

    def fake_ioctl(fd, request, arg):
        requests.append((fd, request, arg))
        return responses[request]

    monkeypatch.setattr(wol.fcntl, "ioctl", fake_ioctl)
    assert wol._interface_broadcast("br0", FakeSock()) == "192.0.2.255"
    assert [r[1] for r in requests] == [0x8915, 0x891B]
    assert all(r[0] == 7 and r[2].startswith(b"br0") for r in requests)


def test_local_broadcasts_skip_loopback_virtual_and_point_to_point(tmp_path, monkeypatch):
    net = tmp_path / "net"
    flags = {
        "eth0": "0x1003", "eth1": "0x1003", "lo": "0x1009",
        "docker0": "0x1003", "br-abc": "0x1003", "veth1": "0x1003",
        "tailscale0": "0x1003", "tun0": "0x10", "wg0": "0x11",
        "eth2": "0x11", "down0": "0x1002",
    }
    for name, value in flags.items():
        (net / name).mkdir(parents=True)
        (net / name / "flags").write_text(value + "\n", encoding="utf-8")
    monkeypatch.setattr(
        wol, "_interface_broadcast",
        lambda name, sock=None: {"eth0": "192.0.2.255", "eth1": "198.51.100.255",
                                 "down0": "203.0.113.255"}.get(name),
    )
    assert wol.local_broadcast_addresses(str(net)) == ["192.0.2.255", "198.51.100.255"]


def test_virbr_interfaces_are_skipped(tmp_path, monkeypatch):
    net = tmp_path / "net"
    for name in ("eth0", "virbr0", "virbr0-nic"):
        (net / name).mkdir(parents=True)
        (net / name / "flags").write_text("0x1003\n", encoding="utf-8")
    monkeypatch.setattr(
        wol, "_interface_broadcast",
        lambda name, sock=None: {"eth0": "192.0.2.255",
                                 "virbr0": "198.51.100.255",
                                 "virbr0-nic": "203.0.113.255"}.get(name),
    )
    assert wol.local_broadcast_addresses(str(net)) == ["192.0.2.255"]


def test_wake_targets_add_local_lan_broadcasts():
    targets = wol.wake_targets("192.0.2.255", ["192.0.2.255", "198.51.100.255"])
    assert targets == ["255.255.255.255", "192.0.2.255", "198.51.100.255"]


def test_helper_sends_to_local_lan_broadcasts(tmp_path):
    wake_dir = tmp_path / "wake-requests"
    _request(wake_dir)
    calls, send = _recorder()
    wake_helper.run_once(wake_dir, send=send, local_broadcasts=["198.51.100.255"])
    assert len(calls) == 1
    assert calls[0][1] == ["255.255.255.255", "192.0.2.255", "198.51.100.255"]


def test_helper_asks_for_the_hosts_own_lan_broadcasts(tmp_path, monkeypatch):
    wake_dir = tmp_path / "wake-requests"
    _request(wake_dir)
    monkeypatch.setattr(wol, "local_broadcast_addresses", lambda: ["198.51.100.255"])
    calls, send = _recorder()
    wake_helper.run_once(wake_dir, send=send)
    assert len(calls) == 1
    assert calls[0][1] == ["255.255.255.255", "192.0.2.255", "198.51.100.255"]


def test_wsl_and_docker_desktop_are_detected():
    assert wake_helper.unsupported_environment_reason(
        osrelease="5.15.153.1-microsoft-standard-WSL2",
        proc_version="Linux version 5.15.153.1-microsoft-standard-WSL2",
    ) == "WSL2"
    assert wake_helper.unsupported_environment_reason(
        osrelease="6.10.14-linuxkit",
        proc_version="Linux version 6.10.14-linuxkit",
    ) == "Docker Desktop"
    assert wake_helper.unsupported_environment_reason(
        osrelease="6.1.0-28-amd64",
        proc_version="Linux version 6.1.0-28-amd64",
    ) is None


def test_helper_stays_silent_on_wsl(tmp_path, monkeypatch, capsys):
    class Stop(BaseException):
        pass

    monkeypatch.setattr(wake_helper, "wake_dir_from_env", lambda: tmp_path)
    monkeypatch.setattr(wake_helper, "unsupported_environment_reason", lambda: "WSL2")
    monkeypatch.setattr(wake_helper.time, "sleep", lambda _s: (_ for _ in ()).throw(Stop()))
    with pytest.raises(Stop):
        wake_helper.main()
    assert not (tmp_path / wol.HEARTBEAT_NAME).exists()
    out = capsys.readouterr().out
    assert "WSL2" in out and "no heartbeat" in out


def test_helper_loop_does_not_stop_after_one_round(tmp_path, monkeypatch):
    calls = []

    class Stop(BaseException):
        pass

    def fake_run_once(wake_dir):
        calls.append(wake_dir)
        return {"sent": 0}

    def fake_sleep(seconds):
        if len(calls) >= 2:
            raise Stop()

    monkeypatch.setattr(wake_helper, "wake_dir_from_env", lambda: tmp_path)
    monkeypatch.setattr(wake_helper, "unsupported_environment_reason", lambda: None)
    monkeypatch.setattr(wake_helper, "run_once", fake_run_once)
    monkeypatch.setattr(wake_helper.time, "sleep", fake_sleep)
    with pytest.raises(Stop):
        wake_helper.main()
    assert len(calls) == 2
    assert wake_helper.SLEEP_INTERVAL_S == 1.0


def test_heartbeat_refreshes_at_30s_but_not_every_second(tmp_path):
    wake_dir = tmp_path / "wake-requests"
    wake_dir.mkdir()
    beat = wake_dir / wol.HEARTBEAT_NAME
    beat.write_text("{}", encoding="utf-8")
    now = time.time()
    fresh = now - 5
    os.utime(beat, (fresh, fresh))
    wake_helper.run_once(wake_dir, local_broadcasts=[], now=now)
    assert beat.stat().st_mtime == pytest.approx(fresh, abs=0.001)
    assert wake_helper.HEARTBEAT_INTERVAL_S <= 30
    old = now - 35
    os.utime(beat, (old, old))
    wake_helper.run_once(wake_dir, local_broadcasts=[], now=now)
    assert time.time() - beat.stat().st_mtime < 5


# ── helper file handling ────────────────────────────────────────────────────


def test_helper_beats_and_sends_a_fresh_request(tmp_path):
    wake_dir = tmp_path / "wake-requests"
    req = _request(wake_dir)
    calls, send = _recorder()
    wake_helper.run_once(wake_dir, send=send, local_broadcasts=[])

    assert (wake_dir / wol.HEARTBEAT_NAME).exists()
    assert len(calls) == 1
    packet, addresses = calls[0]
    assert packet == _packet()
    assert addresses == ["255.255.255.255", "192.0.2.255"]
    assert not req.exists()
    assert (wake_dir / "box.done.json").exists()
    status = json.loads((wake_dir / "box.status.json").read_text(encoding="utf-8"))
    assert status["ok"] is True


def test_helper_hearts_an_empty_run(tmp_path):
    wake_dir = tmp_path / "wake-requests"
    calls, send = _recorder()
    wake_helper.run_once(wake_dir, send=send, local_broadcasts=[])
    beat = wake_dir / wol.HEARTBEAT_NAME
    assert beat.exists() and time.time() - beat.stat().st_mtime < 5
    assert calls == []


def test_expired_request_is_retired_without_sending(tmp_path):
    wake_dir = tmp_path / "wake-requests"
    req = _request(wake_dir, slug="old", age_s=wol.MAX_REQUEST_AGE_S + 30)
    calls, send = _recorder()
    wake_helper.run_once(wake_dir, send=send, local_broadcasts=[])

    assert calls == []
    assert not req.exists()
    assert (wake_dir / "old.done.json").exists()
    status = json.loads((wake_dir / "old.status.json").read_text(encoding="utf-8"))
    assert status["ok"] is False and "expired" in status["detail"]


def test_folders_links_huge_and_odd_names_do_not_block_the_helper(tmp_path):
    wake_dir = tmp_path / "wake-requests"
    wake_dir.mkdir(parents=True)
    (wake_dir / "a.request.json").mkdir()  # directory named like a request
    target = tmp_path / "outside.json"
    target.write_text(json.dumps({"slug": "linked", "mac": _MAC, "ip": "192.0.2.20",
                                  "broadcast": "192.0.2.255"}), encoding="utf-8")
    (wake_dir / "b.request.json").symlink_to(target)
    huge = wake_dir / "c.request.json"
    huge.write_text(
        json.dumps({"slug": "huge", "mac": _MAC, "ip": "192.0.2.20",
                    "broadcast": "192.0.2.255"}) + " " * (wol.MAX_REQUEST_BYTES + 100),
        encoding="utf-8",
    )
    odd = wake_dir / 'd\n"$;.request.json'
    odd.write_text("{broken", encoding="utf-8")
    good = _request(wake_dir, slug="good")
    calls, send = _recorder()
    wake_helper.run_once(wake_dir, send=send, local_broadcasts=[])

    assert len(calls) == 1
    assert (wake_dir / "a.request.json").is_dir()
    assert (wake_dir / "b.request.json").is_symlink() and target.exists()
    assert not huge.exists() and not odd.exists() and not good.exists()
    status = json.loads((wake_dir / "c.status.json").read_text(encoding="utf-8"))
    assert "larger" in status["detail"]


def test_non_regular_request_names_are_logged_once(tmp_path, capsys):
    wake_dir = tmp_path / "wake-requests"
    wake_dir.mkdir(parents=True)
    (wake_dir / "folder.request.json").mkdir()
    target = tmp_path / "target.json"
    target.write_text("{}", encoding="utf-8")
    (wake_dir / "link.request.json").symlink_to(target)
    os.mkfifo(wake_dir / "pipe.request.json")
    calls, send = _recorder()
    wake_helper.run_once(wake_dir, send=send, local_broadcasts=[])
    wake_helper.run_once(wake_dir, send=send, local_broadcasts=[])
    out = capsys.readouterr().out
    assert calls == []
    for name in ("folder.request.json", "link.request.json", "pipe.request.json"):
        assert out.count(f"skipping non-regular request '{name}'") == 1


def test_malformed_file_is_skipped_and_a_good_one_still_sends(tmp_path):
    wake_dir = tmp_path / "wake-requests"
    bad = wake_dir / "bad.request.json"
    wake_dir.mkdir(parents=True, exist_ok=True)
    bad.write_text("{broken", encoding="utf-8")
    good = _request(wake_dir, slug="good")
    calls, send = _recorder()
    wake_helper.run_once(wake_dir, send=send, local_broadcasts=[])

    assert len(calls) == 1
    assert not bad.exists() and not good.exists()
    status = json.loads((wake_dir / "bad.status.json").read_text(encoding="utf-8"))
    assert status["ok"] is False and "malformed" in status["detail"]


# ── compose service ─────────────────────────────────────────────────────────


def _svc() -> dict:
    return COMPOSE["services"]["wake-helper"]


def test_wake_helper_only_starts_on_the_profile_and_uses_host_network():
    svc = _svc()
    assert svc["profiles"] == ["wake-helper"]
    assert svc["network_mode"] == "host"
    assert "networks" not in svc
    assert svc["image"] == COMPOSE["services"]["backend"]["image"]
    assert svc["entrypoint"] == ["python", "-m", "app.services.wake_helper"]


def test_wake_helper_shares_only_the_wake_folder_and_has_least_rights():
    svc = _svc()
    assert svc["volumes"] == ["${HOME}/.mc/wake-requests:/wake-requests"]
    assert "env_file" not in svc
    assert svc["environment"] == {"PYTHONDONTWRITEBYTECODE": "1"}
    assert svc["cap_drop"] == ["ALL"] and "cap_add" not in svc
    assert svc["security_opt"] == ["no-new-privileges:true"]
    assert svc["read_only"] is True and svc["init"] is True
    assert svc["user"] != "0" and not svc["user"].startswith("0:")
    assert svc["mem_limit"] and svc["cpus"] and svc["pids_limit"] <= 64
    assert svc["restart"] == "unless-stopped"
    assert "privileged" not in svc and "ports" not in svc
    assert not any("docker.sock" in str(v) for v in svc["volumes"])


def test_wake_helper_environment_is_the_mounted_folder(tmp_path, monkeypatch):
    wake_dir = tmp_path / "wake-requests"
    wake_dir.mkdir()
    assert wake_helper.wake_dir_from_env({"MC_WAKE_REQUEST_DIR": str(wake_dir)}) == wake_dir
    assert wake_helper.wake_dir_from_env({}) == Path("/wake-requests")


@pytest.mark.skipif(sys.platform != "linux", reason="asks the Linux kernel")
def test_the_kernel_itself_answers_the_broadcast_of_a_card():
    # No stand-in: with one wrong request number every other test stayed green.
    assert wol._interface_broadcast("lo") == "127.255.255.255"
