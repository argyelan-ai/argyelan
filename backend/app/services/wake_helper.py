"""Linux Wake-on-LAN helper (compose service `wake-helper`).

The backend drops a request file into the host's wake folder because it cannot
send an L2 broadcast from its bridge network. On Linux this tiny service runs
with host networking, reads the same requests as the Mac launchd watcher, sends
the magic packet itself to the limited broadcast, the request's broadcast and
every real LAN interface broadcast, touches the shared heartbeat every 30 s,
and retires every request.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import stat
import time
from pathlib import Path
from typing import Callable, Dict, Optional

from app.services import wol

DEFAULT_WAKE_DIR = "/wake-requests"
SLEEP_INTERVAL_S = 1.0
HEARTBEAT_INTERVAL_S = wol.HEARTBEAT_INTERVAL_S

Send = Callable[[bytes, list], Dict[str, list]]
_reported_non_regular: set = set()


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def log(msg: str) -> None:
    print(f"[{_now_iso()}] wake-helper: {msg}", flush=True)


def wake_dir_from_env(env: Optional[Dict[str, str]] = None) -> Path:
    source = os.environ if env is None else env
    return Path(source.get("MC_WAKE_REQUEST_DIR", DEFAULT_WAKE_DIR))


def _read_text(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def unsupported_environment_reason(
    *,
    osrelease: Optional[str] = None,
    proc_version: Optional[str] = None,
) -> Optional[str]:
    """Name the virtualized hosts where host networking is not the LAN.

    WSL2 kernels carry ``microsoft`` in ``/proc/sys/kernel/osrelease``;
    Docker Desktop (Linux) runs a LinuxKit VM kernel, so ``linuxkit`` appears
    in ``/proc/sys/kernel/osrelease``/``/proc/version``.
    """
    release = _read_text("/proc/sys/kernel/osrelease") if osrelease is None else osrelease
    version = _read_text("/proc/version") if proc_version is None else proc_version
    text = f"{release} {version}".lower()
    if "microsoft" in text or "wsl" in text:
        return "WSL2"
    if "linuxkit" in text or "docker-desktop" in text:
        return "Docker Desktop"
    return None


def send_packet(packet: bytes, addresses: list) -> Dict[str, list]:
    return wol.send_udp_packet(packet, addresses, port=wol.WOL_PORT)


def _write_status(req_path: Path, slug: str, ok: bool, detail: str) -> None:
    base = req_path.name[: -len(wol.REQUEST_SUFFIX)] if req_path.name.endswith(wol.REQUEST_SUFFIX) else req_path.stem
    status_path = req_path.with_name(f"{base}.status.json")
    try:
        status_path.write_text(
            json.dumps({"slug": slug, "ok": ok, "ran_at": _now_iso(), "detail": detail}, indent=2),
            encoding="utf-8",
        )
    except OSError as exc:
        log(f"  ! could not write status {status_path.name!r}: {exc}")


def _retire(req_path: Path) -> None:
    base = req_path.name[: -len(wol.REQUEST_SUFFIX)] if req_path.name.endswith(wol.REQUEST_SUFFIX) else req_path.stem
    done_path = req_path.with_name(f"{base}.done.json")
    try:
        os.replace(req_path, done_path)
    except OSError as exc:
        log(f"  ! could not move to {done_path.name!r}: {exc} — deleting request instead")
        try:
            req_path.unlink()
        except OSError as exc2:
            log(f"  !! could not delete {req_path.name!r}: {exc2}")


def _beat(wake_dir: Path, *, now: Optional[float] = None) -> bool:
    """Touch the heartbeat at most every HEARTBEAT_INTERVAL_S; no needless writes."""
    heartbeat = wake_dir / wol.HEARTBEAT_NAME
    current = time.time() if now is None else now
    try:
        if current - heartbeat.stat().st_mtime < HEARTBEAT_INTERVAL_S:
            return False
    except OSError:
        pass
    try:
        wol.touch_heartbeat(heartbeat)
        return True
    except OSError as exc:
        log(f"  ! could not write heartbeat: {exc}")
        return False


def _process_request(
    req_path: Path,
    *,
    send: Send,
    max_age: int,
    now: Optional[float],
    local_broadcasts: Optional[list],
) -> bool:
    slug = req_path.name[: -len(wol.REQUEST_SUFFIX)]
    try:
        info = req_path.lstat()
    except OSError as exc:
        log(f"  skipping unreadable request {req_path.name!r}: {exc}")
        return False
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        if req_path.name not in _reported_non_regular:
            log(f"  skipping non-regular request {req_path.name!r}")
            _reported_non_regular.add(req_path.name)
        return False
    _reported_non_regular.discard(req_path.name)
    age = wol.request_age_s(req_path, now=now)
    if age is not None and age > max_age:
        detail = f"expired: waited {int(age)} s (limit {max_age} s) — not woken"
        log(f"  request {req_path.name!r} {detail}")
        _write_status(req_path, slug, ok=False, detail=detail)
        _retire(req_path)
        return False
    try:
        req = wol.parse_request(req_path)
        packet = wol.build_magic_packet(req["mac"])
    except (OSError, ValueError) as exc:
        log(f"  malformed/unreadable request {req_path.name!r}: {exc} — skipping & retiring")
        _write_status(req_path, slug, ok=False, detail=f"malformed: {exc}")
        _retire(req_path)
        return False

    addresses = wol.wake_targets(req["broadcast"], local_broadcasts=local_broadcasts)
    log(f"  waking {req['slug']!r} (mac={req['mac']} ip={req['ip']} bcast={req['broadcast']})")
    sent: list = []
    failed: list = []
    try:
        result = send(packet, addresses)
        if isinstance(result, dict):
            sent = list(result.get("sent", []))
            failed = list(result.get("failed", []))
        else:
            sent = list(addresses)
    except Exception as exc:  # never crash the loop
        failed = [f"send: {exc}"]
    ok = bool(sent)
    if ok:
        detail = f"sent to {', '.join(sent)}"
        if failed:
            detail += f"; failed: {', '.join(failed)}"
            log(f"    ! some addresses failed: {', '.join(failed)}")
    else:
        detail = "send failed" + (f": {', '.join(failed)}" if failed else ": no address")
        log(f"    ! {detail}")
    _write_status(req_path, req["slug"], ok=ok, detail=detail)
    _retire(req_path)
    return ok


def run_once(
    wake_dir: Path,
    *,
    send: Optional[Send] = None,
    max_age: Optional[int] = None,
    now: Optional[float] = None,
    local_broadcasts: Optional[list] = None,
) -> Dict[str, int]:
    wake_dir = Path(wake_dir)
    try:
        wake_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        log(f"wake dir {wake_dir} missing and not creatable: {exc}")
        return {"sent": 0}
    current = time.time() if now is None else now
    _beat(wake_dir, now=current)
    sender = send or send_packet
    limit = wol.MAX_REQUEST_AGE_S if max_age is None else max_age
    sent = 0
    for req_path in sorted(wake_dir.glob("*" + wol.REQUEST_SUFFIX)):
        try:
            if _process_request(
                req_path,
                send=sender,
                max_age=limit,
                now=current,
                local_broadcasts=local_broadcasts,
            ):
                sent += 1
        except Exception as exc:  # one bad file never kills the run
            log(f"  !! unhandled error on {req_path.name!r}: {exc}")
    for name in list(_reported_non_regular):
        if not os.path.lexists(wake_dir / name):
            _reported_non_regular.discard(name)
    return {"sent": sent}


def main() -> int:
    wake_dir = wake_dir_from_env()
    reason = unsupported_environment_reason()
    if reason:
        log(f"{reason} detected — host networking is not a real LAN; staying silent (no heartbeat)")
        while True:
            time.sleep(SLEEP_INTERVAL_S)
    while True:
        run_once(wake_dir)
        time.sleep(SLEEP_INTERVAL_S)


if __name__ == "__main__":
    raise SystemExit(main())
