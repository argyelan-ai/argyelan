"""Shared Wake-on-LAN request format and magic-packet builder.

One place for both wake helpers: the Mac launchd watcher (scripts/launchd)
and the Linux compose service
(app.services.wake_helper). Standard library only and Python 3.9 compatible:
the Mac runs this module with its system Python.
"""
from __future__ import annotations

import fcntl
import ipaddress
import json
import os
import re
import socket
import stat
import struct
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

HEARTBEAT_NAME = "watcher.alive"
REQUEST_SUFFIX = ".request.json"
MAX_REQUEST_AGE_S = 300
MAX_REQUEST_BYTES = 4096
HEARTBEAT_MAX_AGE_S = 90
HEARTBEAT_INTERVAL_S = 30
REQUEST_STALE_S = 120
WOL_PORT = 9
LIMITED_BROADCAST = "255.255.255.255"

# Linux interface flags and ioctl for the IPv4 broadcast address.
_IFF_UP = 0x1
_IFF_BROADCAST = 0x2
_IFF_LOOPBACK = 0x8
_IFF_POINTOPOINT = 0x10
_SIOCGIFADDR = 0x8915
_SIOCGIFNETMASK = 0x891B
_VIRTUAL_PREFIXES = tuple(
    "docker veth br- virbr tailscale tun tap wg utun zt cni flannel podman kube-ipvs vnet lxc lxd".split()
)


def normalize_mac(mac: str) -> bytes:
    """Six MAC bytes from common text forms; raises ValueError otherwise."""
    compact = re.sub(r"[^0-9A-Fa-f]", "", str(mac))
    if len(compact) != 12:
        raise ValueError(f"invalid MAC address: {mac!r}")
    return bytes.fromhex(compact)


def build_magic_packet(mac: str) -> bytes:
    """The 102-byte Wake-on-LAN magic packet."""
    return b"\xff" * 6 + normalize_mac(mac) * 16


def broadcast_targets(broadcast: str) -> List[str]:
    """Limited broadcast plus the request's subnet broadcast (deduplicated)."""
    targets = [LIMITED_BROADCAST]
    try:
        address = str(ipaddress.IPv4Address(str(broadcast).strip()))
    except (ipaddress.AddressValueError, ValueError):
        return targets
    if address not in targets:
        targets.append(address)
    return targets


def _interface_broadcast(ifname: str, sock: Optional[socket.socket] = None) -> Optional[str]:
    """IPv4 broadcast address computed from the interface address and netmask."""
    own = sock is None
    if sock is None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        request = struct.pack("256s", ifname[:15].encode("utf-8", "replace"))
        address_raw = fcntl.ioctl(sock.fileno(), _SIOCGIFADDR, request)
        mask_raw = fcntl.ioctl(sock.fileno(), _SIOCGIFNETMASK, request)
        address = socket.inet_ntoa(address_raw[20:24])
        mask = socket.inet_ntoa(mask_raw[20:24])
        mask_value = int(ipaddress.IPv4Address(mask))
        if mask_value == 0:
            return None
        broadcast = int(ipaddress.IPv4Address(address)) | (~mask_value & 0xFFFFFFFF)
        return str(ipaddress.IPv4Address(broadcast))
    except (OSError, ValueError):
        return None
    finally:
        if own:
            sock.close()


def local_broadcast_addresses(sysfs: str = "/sys/class/net") -> List[str]:
    """Broadcast address of every real LAN interface (Linux, all routes).

    Reads interface flags and skips loopback, point-to-point links (Tailscale,
    WireGuard, TUN/TAP), Docker bridges/veth and other virtual links. It does
    not look at the default route, so a LAN on a secondary interface counts.
    """
    root = Path(sysfs)
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return []
    targets: List[str] = []
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        for name in names:
            if name.startswith(_VIRTUAL_PREFIXES):
                continue
            try:
                flags = int((root / name / "flags").read_text(encoding="utf-8").strip(), 16)
            except (OSError, ValueError):
                continue
            if flags & (_IFF_LOOPBACK | _IFF_POINTOPOINT):
                continue
            if not flags & _IFF_UP or not flags & _IFF_BROADCAST:
                continue
            address = _interface_broadcast(name, sock)
            if address and address != "0.0.0.0" and address not in targets:
                targets.append(address)
    finally:
        sock.close()
    return targets


def wake_targets(broadcast: str, local_broadcasts: Optional[Iterable[str]] = None) -> List[str]:
    """Limited broadcast, requested broadcast and every local LAN broadcast."""
    targets = broadcast_targets(broadcast)
    extra = local_broadcast_addresses() if local_broadcasts is None else local_broadcasts
    for address in extra:
        if address and address not in targets:
            targets.append(address)
    return targets


def parse_request(
    path: Path,
    *,
    default_mac: str = "",
    default_ip: str = "",
    default_broadcast: str = LIMITED_BROADCAST,
) -> Dict[str, str]:
    """Read one request file; malformed content raises ValueError."""
    target = Path(path)
    try:
        info = target.lstat()
    except OSError as exc:
        raise ValueError(str(exc)) from exc
    if stat.S_ISLNK(info.st_mode):
        raise ValueError("request is a symlink")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("request is not a regular file")
    if info.st_size > MAX_REQUEST_BYTES:
        raise ValueError(f"request larger than {MAX_REQUEST_BYTES} bytes")
    with open(target, "rb") as handle:
        raw = handle.read(MAX_REQUEST_BYTES + 1)
    if len(raw) > MAX_REQUEST_BYTES:
        raise ValueError(f"request larger than {MAX_REQUEST_BYTES} bytes")
    data: Any = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("request is not a JSON object")
    name = target.name
    slug = str(data.get("slug") or (name[: -len(REQUEST_SUFFIX)] if name.endswith(REQUEST_SUFFIX) else name))
    mac = str(data.get("mac") or default_mac)
    normalize_mac(mac)  # validate the request's address before anyone sends it
    ip = str(data.get("ip") or default_ip)
    broadcast = str(data.get("broadcast") or default_broadcast)
    return {"slug": slug, "mac": mac, "ip": ip, "broadcast": broadcast}


def request_age_s(path: Path, now: Optional[float] = None) -> Optional[float]:
    try:
        return (time.time() if now is None else now) - Path(path).stat().st_mtime
    except OSError:
        return None


def touch_heartbeat(path: Path) -> None:
    """Update the heartbeat's mtime in place; create it only when missing."""
    try:
        os.utime(path, None)
    except FileNotFoundError:
        path.write_text(json.dumps({"pid": os.getpid()}) + "\n", encoding="utf-8")


def send_udp_packet(
    packet: bytes,
    addresses: Iterable[str],
    *,
    port: int = WOL_PORT,
    sock: Optional[socket.socket] = None,
) -> Dict[str, List[str]]:
    """Send one magic packet per address; one failure never blocks the others."""
    sent: List[str] = []
    failed: List[str] = []
    own = sock is None
    if sock is None:
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        except Exception as exc:
            return {"sent": sent, "failed": [f"socket: {exc}"]}
    try:
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        except Exception as exc:
            failed.append(f"socket option: {exc}")
        for address in addresses:
            try:
                sock.sendto(packet, (address, port))
                sent.append(address)
            except Exception as exc:
                failed.append(f"{address}: {exc}")
    finally:
        if own:
            sock.close()
    return {"sent": sent, "failed": failed}
