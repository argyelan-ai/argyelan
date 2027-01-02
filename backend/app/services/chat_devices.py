"""Devices a chat may use (``docs/specs/chat-devices.md``), part 3: access of a
person, setup of the key and taking it away.

MC's own key is Ed25519 and lives only in the vault (``credentials``), encrypted;
nothing here returns, logs or puts it into an exception. The host key of a device
is never learned from a connection: only the report route and a pasted line bring
it in, and a connection must present exactly that key.
"""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import logging
import re
import secrets
import time
import uuid
from collections.abc import Iterable
from datetime import datetime, timedelta
from urllib.parse import urlsplit

import asyncssh
from sqlalchemy import and_, delete, exists, or_, update
from sqlalchemy.exc import IntegrityError
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.config import settings
from app.device_names import SLUG_RE, device_slug, valid_slug
from app.models.chat_device import DeviceAccess, DeviceRun, DeviceVisit
from app.models.credential import Credential
from app.models.host import Host
from app.services import device_exec
from app.services.device_exec import Target
from app.services.encryption import encrypt, safe_decrypt
from app.services.heads.redact import mask_text
from app.services.ssh_host_keys import export_key, parse_key
from app.utils import ensure_aware, utcnow

logger = logging.getLogger("mc.chat_devices")

ACCOUNT = "argyelan"
ACCOUNT_MARK = "Argyelan MC device access"
SETUP_TTL = timedelta(minutes=15)
WORD_BYTES = 32
MAX_REPORT_BODY = 4096
VISIT_PAGE = 20
VISIT_KEEP = timedelta(days=90)
REMOVE_LIMIT_S = 60
REMOVAL_WAIT_MIN_S = 5.0
REMOVAL_WAIT_MAX_S = 300.0
REMOVAL_IDLE_S = 300.0

CODE_STATUS = {
    "devices_off": 409,
    "device_unknown": 404,
    "name_taken": 409,
    "device_known": 409,
    "https_needed": 409,
    "no_key": 409,
    "bad_host_key": 422,
    "setup_word_invalid": 404,
    "too_long": 422,
    "bad_request": 422,
    "bad_slug": 409,
    "not_ready": 409,
}

_removal_due: dict[uuid.UUID, float] = {}
_removal_waits: dict[uuid.UUID, float] = {}
_removal_hold_logged: set[uuid.UUID] = set()
_removal_wake_event: asyncio.Event | None = None
_removal_wake_loop: asyncio.AbstractEventLoop | None = None


def _wake_event() -> asyncio.Event:
    global _removal_wake_event, _removal_wake_loop
    loop = asyncio.get_running_loop()
    if _removal_wake_event is None or _removal_wake_loop is not loop:
        _removal_wake_event = asyncio.Event()
        _removal_wake_loop = loop
    return _removal_wake_event


def wake_removal() -> None:
    try:
        _wake_event().set()
    except RuntimeError:
        pass


def _forget_removal_schedule(host_id: uuid.UUID) -> None:
    _removal_due.pop(host_id, None)
    _removal_waits.pop(host_id, None)


def _schedule_removal(host_id: uuid.UUID, now: float) -> None:
    previous = _removal_waits.get(host_id)
    wait = REMOVAL_WAIT_MIN_S if previous is None else min(previous * 2, REMOVAL_WAIT_MAX_S)
    _removal_waits[host_id] = wait
    _removal_due[host_id] = now + wait


_ADDRESS = re.compile(r"^[^\s\x00-\x1f]{1,255}$")
_WORD = re.compile(r"^[A-Za-z0-9_-]{32,128}$")
_PUBKEY = re.compile(r"^ssh-ed25519 [A-Za-z0-9+/]+={0,2}$")
_ACCOUNT = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_HOSTNAME = re.compile(r"(?i)^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$")


class Refused(Exception):
    """A code of the contract; the router turns it into ``{"reason": ...}``."""

    def __init__(self, reason: str, status: int | None = None, **more) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status = status if status is not None else CODE_STATUS.get(reason, 409)
        self.more = more


def enabled() -> bool:
    return bool(settings.chat_devices)


def switched_on() -> None:
    if not enabled():
        raise Refused("devices_off")


def _iso(value: datetime | None) -> str | None:
    return ensure_aware(value).isoformat() if value is not None else None


def _mask(value: str | None) -> str | None:
    return mask_text(value) if isinstance(value, str) else value


# ── keys ────────────────────────────────────────────────────────────────────


def canonical_host_key(line: object) -> str | None:
    """One complete ``ssh-ed25519`` public key line → type + key, no comment."""
    if not isinstance(line, str):
        return None
    text = line.strip()
    if not text or "\n" in text or "\r" in text or any(ord(c) < 32 for c in text):
        return None
    parts = text.split()
    if len(parts) < 2 or parts[0] != "ssh-ed25519":
        return None
    if any(c in text for c in "\x00"):
        return None
    key = parse_key(text)
    if key is None or key.get_algorithm() != "ssh-ed25519":
        return None
    parts_out = export_key(key).split()
    if len(parts_out) < 2:
        return None
    out = f"{parts_out[0]} {parts_out[1]}"
    return out if _PUBKEY.fullmatch(out) else None


def _make_keypair() -> tuple[str, str]:
    key = asyncssh.generate_private_key("ssh-ed25519")
    private = key.export_private_key().decode()
    parsed = parse_key(key.export_public_key().decode().strip())
    parts_out = export_key(parsed).split() if parsed is not None else []
    public = f"{parts_out[0]} {parts_out[1]}" if len(parts_out) >= 2 else None
    if public is None:
        raise RuntimeError("no key")
    return private, public


def _credential_key(credential: Credential | None) -> tuple[str | None, str | None]:
    """(public line, private PEM) when both are readable; never logs either."""
    if credential is None:
        return None, None
    try:
        raw = safe_decrypt(credential.encrypted_data)
    except Exception:  # noqa: BLE001 — safe_decrypt already catches; no secret in messages
        raw = None
    if not raw:
        return None, None
    try:
        data = json.loads(raw)
    except Exception:  # noqa: BLE001
        return None, None
    if not isinstance(data, dict):
        return None, None
    private = data.get("private_key_pem")
    if not isinstance(private, str) or not private.strip():
        return None, None
    try:
        key = asyncssh.import_private_key(private)
    except Exception:  # noqa: BLE001 — exception text never carries the PEM
        return None, None
    try:
        parsed = parse_key(key.export_public_key().decode().strip())
        parts_out = export_key(parsed).split() if parsed is not None else []
        public = f"{parts_out[0]} {parts_out[1]}" if len(parts_out) >= 2 else None
    except Exception:  # noqa: BLE001
        return None, None
    if not _PUBKEY.fullmatch(public or ""):
        return None, None
    return public, private


def _new_credential(host: Host) -> Credential:
    private, public = _make_keypair()
    return Credential(
        name=f"Device — {host.slug}"[:200],
        credential_type="ssh_key",
        encrypted_data=encrypt(json.dumps({
            "private_key_pem": private, "public_key": public, "username": ACCOUNT,
        })),
    )


def _replace_credential_key(credential: Credential | None, host: Host) -> Credential:
    if credential is None:
        return _new_credential(host)
    private, public = _make_keypair()
    credential.name = f"Device — {host.slug}"[:200]
    credential.credential_type = "ssh_key"
    credential.encrypted_data = encrypt(json.dumps({
        "private_key_pem": private, "public_key": public, "username": ACCOUNT,
    }))
    return credential


# ── target and address ───────────────────────────────────────────────────────


def _split_address(address: str) -> tuple[str, int]:
    raw = (address or "").strip()
    if raw.startswith("["):
        host, sep, rest = raw[1:].partition("]")
        if sep and rest.startswith(":"):
            port = rest[1:]
            if port.isdigit() and 0 < int(port) < 65536:
                return host, int(port)
        return raw, 22
    if raw.count(":") == 1:
        host, port = raw.rsplit(":", 1)
        if host and port.isdigit() and 0 < int(port) < 65536:
            return host, int(port)
    return raw, 22


def _target(system: str, address: str, account: str, host_key: str | None, credential_id: uuid.UUID) -> Target:
    host, port = _split_address(address)
    return Target(system=system, address=host, account=account, host_key=host_key or "",
                  credential_id=credential_id, port=port)


def _target_of(access: DeviceAccess, *, address: str | None = None) -> Target:
    return _target(access.system, access.address if address is None else address,
                   access.account, access.host_key, access.credential_id)


def _clean_address(value: object) -> str:
    if not isinstance(value, str):
        raise Refused("bad_request", 422)
    value = value.strip().lower()
    if not value or not _ADDRESS.fullmatch(value):
        raise Refused("bad_request", 422)
    return value


# ── serialization ───────────────────────────────────────────────────────────


def _visit_brief(v: DeviceVisit) -> dict:
    return {
        "id": str(v.id),
        "hostId": str(v.host_id) if v.host_id else None,
        "hostName": v.host_name,
        "chatId": str(v.chat_id) if v.chat_id else None,
        "chatTitle": v.chat_title,
        "state": v.state,
        "wants": v.wants,
        "why": _mask(v.why),
        "command": _mask(v.command),
        "askedAt": _iso(v.asked_at),
        "askUntil": _iso(v.ask_until),
        "span": v.span,
        "openedAt": _iso(v.opened_at),
        "until": _iso(v.until),
        "endedAt": _iso(v.ended_at),
        "endedWhy": v.ended_why,
        "createdAt": _iso(v.created_at),
    }


def _run_view(r: DeviceRun, device: str) -> dict:
    seconds = None
    if r.started_at is not None and r.ended_at is not None:
        seconds = max(0, int((ensure_aware(r.ended_at) - ensure_aware(r.started_at)).total_seconds()))
    return {
        "id": str(r.id),
        "device": device,
        "state": r.state,
        "reason": r.reason,
        "exitCode": r.exit_code,
        "seconds": seconds,
        "output": _mask(r.output),
        "cut": r.output_cut,
        "masked": r.masked,
    }


def _visit_full(v: DeviceVisit, runs: Iterable[DeviceRun], device: str) -> dict:
    out = _visit_brief(v)
    # The person's history also says what ran and when; a chat knows that of its own runs.
    out["runs"] = [{**_run_view(r, device), "command": _mask(r.command), "startedAt": _iso(r.started_at)} for r in runs]
    return out


async def _open_visits(session: AsyncSession, host_id: uuid.UUID) -> list[dict]:
    rows = (await session.exec(
        select(DeviceVisit).where(DeviceVisit.host_id == host_id, DeviceVisit.state == "open")
        .order_by(DeviceVisit.opened_at.desc(), DeviceVisit.created_at.desc())
    )).all()
    return [_visit_brief(v) for v in rows]


async def device_view(session: AsyncSession, host: Host, access: DeviceAccess | None,
                      *, with_visits: bool = True) -> dict:
    if access is None:
        return {
            "id": str(host.id), "slug": host.slug, "name": host.display_name,
            "address": None, "account": None, "setup": "none", "reach": None,
            "locked": False, "hostKey": None, "checkedAt": None,
            "openVisits": [],
        }
    return {
        "id": str(host.id),
        "slug": host.slug,
        "name": host.display_name,
        "address": access.address,
        "account": access.account,
        "setup": access.state,
        "reach": access.check_result,
        "locked": bool(access.locked),
        "hostKey": access.host_key,
        "checkedAt": _iso(access.checked_at),
        "removingSince": _iso(access.removing_since),
        "openVisits": await _open_visits(session, host.id) if with_visits else [],
    }


# ── hosts and accesses ───────────────────────────────────────────────────────


async def find_host(session: AsyncSession, ident: object) -> Host | None:
    if isinstance(ident, uuid.UUID):
        return await session.get(Host, ident)
    text = str(ident)
    try:
        number = uuid.UUID(text)
    except ValueError:
        number = None
    if number is not None:
        host = await session.get(Host, number)
        if host is not None:
            return host
    return (await session.exec(select(Host).where(Host.slug == text))).first()


async def get_device(session: AsyncSession, ident: object, *, allow_hidden: bool = False) -> tuple[Host, DeviceAccess]:
    host = await find_host(session, ident)
    if host is None or (host.devices_hidden and not allow_hidden):
        raise Refused("device_unknown", 404)
    access = await session.get(DeviceAccess, host.id)
    if access is None:
        raise Refused("device_unknown", 404)
    return host, access


async def _purge_old_visits(session: AsyncSession, host_id: uuid.UUID | None = None) -> None:
    cutoff = utcnow() - VISIT_KEEP
    q = select(DeviceVisit.id).where(DeviceVisit.created_at < cutoff)
    if host_id is not None:
        q = q.where(DeviceVisit.host_id == host_id)
    ids = list((await session.exec(q)).all())
    if not ids:
        return
    # Chunked: SQLite's parameter limit is 999.
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        await session.exec(delete(DeviceRun).where(DeviceRun.visit_id.in_(part)))
        await session.exec(delete(DeviceVisit).where(DeviceVisit.id.in_(part)))


# ── lock / removal / key change: the one table function ─────────────────────


async def _notify_changed(session: AsyncSession, chat_ids: Iterable[uuid.UUID | None]) -> None:
    from app.services.chat_devices_state import changed

    for chat_id in sorted({cid for cid in chat_ids if cid is not None}):
        await changed(session, chat_id)


async def end_use(session: AsyncSession, host_id: uuid.UUID, why: str, *, chat_id: uuid.UUID | None = None) -> None:
    """Shuts open windows and asks and holds the running command on the tables.

    The next part ends the command on the device and proves it; this part and
    every caller use this one place, so no caller invents its own end. The
    chats whose ask, window or hold changed are told in the same transaction,
    in a fixed order of their ids.
    """
    now = utcnow()
    visits = update(DeviceVisit).where(
        DeviceVisit.host_id == host_id,
        DeviceVisit.state.in_(("open", "asked")),
    )
    runs = update(DeviceRun).where(DeviceRun.host_id == host_id, DeviceRun.state == "running")
    if chat_id is not None:
        visits = visits.where(DeviceVisit.chat_id == chat_id)
        runs = runs.where(DeviceRun.visit_id.in_(
            select(DeviceVisit.id).where(DeviceVisit.host_id == host_id, DeviceVisit.chat_id == chat_id)
        ))
    # The chats to tell come from the rows that changed, not from a look before.
    affected = set((await session.execute(
        visits.values(state="ended", ended_why=why, ended_at=now).returning(DeviceVisit.chat_id)
    )).scalars().all())
    # No proof yet that the command ended: unknown keeps the device, with the stop asked.
    stopped = (await session.execute(
        runs.values(state="unknown", stop_asked_at=now).returning(DeviceRun.visit_id)
    )).scalars().all()
    if stopped:
        affected |= set((await session.exec(
            select(DeviceVisit.chat_id).where(DeviceVisit.id.in_(stopped))
        )).all())
    await _notify_changed(session, affected)


# ── the person's routes ──────────────────────────────────────────────────────


async def list_devices(session: AsyncSession) -> list[dict]:
    switched_on()
    hosts = (await session.exec(select(Host).where(Host.devices_hidden == False))).all()  # noqa: E712
    hosts = sorted(hosts, key=lambda h: (h.ui_order, h.slug))
    out = []
    for host in hosts:
        access = await session.get(DeviceAccess, host.id)
        out.append(await device_view(session, host, access))
    return out


async def _check_address_free(session: AsyncSession, address: str, *, except_host: uuid.UUID | None = None) -> None:
    q = select(DeviceAccess).where(DeviceAccess.address == address, DeviceAccess.state != "removing")
    if except_host is not None:
        q = q.where(DeviceAccess.host_id != except_host)
    if (await session.exec(q)).first() is not None:
        raise Refused("device_known")


async def _new_access(session: AsyncSession, host: Host, address: str) -> DeviceAccess:
    credential = _new_credential(host)
    session.add(credential)
    await session.flush()
    access = DeviceAccess(
        host_id=host.id, system="windows", address=address, account=ACCOUNT,
        credential_id=credential.id, state="waiting",
    )
    session.add(access)
    await session.flush()
    return access


async def _unique_device_slug(session: AsyncSession, name: str) -> str:
    base = device_slug(name)[:64] or "device"
    candidate = base
    number = 2
    while (await session.exec(select(Host).where(Host.slug == candidate))).first() is not None:
        suffix = f"-{number}"
        candidate = (base[:64 - len(suffix)].rstrip("-") or "device") + suffix
        number += 1
    return candidate


async def create_device(session: AsyncSession, *, name: str | None, host_id: str | None, address: str) -> dict:
    switched_on()
    addr = _clean_address(address)
    if (name is None) == (host_id is None):
        raise Refused("bad_request", 422)

    if host_id is not None:
        host = await find_host(session, host_id)
        if host is None:
            raise Refused("device_unknown", 404)
        if not valid_slug(host.slug):
            raise Refused("bad_slug")
        existing = await session.get(DeviceAccess, host.id)
        if existing is not None:
            raise Refused("device_known")
        await _check_address_free(session, addr)
        if host.devices_hidden:
            await _purge_old_visits(session, host.id)
        host.devices_hidden = False
        try:
            access = await _new_access(session, host, addr)
            await session.commit()
        except IntegrityError:
            await session.rollback()
            raise Refused("device_known") from None
        return await device_view(session, host, access)

    assert name is not None
    name = name.strip()
    if not name or len(name) > 128:
        raise Refused("bad_request", 422)

    by_name = (await session.exec(select(Host).where(Host.display_name == name))).all()
    hidden = [h for h in by_name if h.devices_hidden]
    visible = [h for h in by_name if not h.devices_hidden]
    if visible:
        raise Refused("name_taken")
    if hidden:
        host = sorted(hidden, key=lambda h: (h.created_at.timestamp() if h.created_at else 0.0, str(h.id)))[0]
        if not valid_slug(host.slug):
            raise Refused("bad_slug")
        await _check_address_free(session, addr)
        host.devices_hidden = False
        host.updated_at = utcnow()
        await _purge_old_visits(session, host.id)
        candidate = host.slug
    else:
        await _check_address_free(session, addr)
        for _ in range(8):
            candidate = await _unique_device_slug(session, name)
            host = Host(slug=candidate, display_name=name, kind="ssh", ui_order=0)
            session.add(host)
            try:
                await session.flush()
                break
            except IntegrityError:
                await session.rollback()
                taken_name = (await session.exec(select(Host).where(
                    Host.display_name == name, Host.devices_hidden == False  # noqa: E712
                ))).first()
                if taken_name is not None:
                    raise Refused("name_taken") from None
        else:
            raise Refused("name_taken")

    try:
        access = await _new_access(session, host, addr)
        await session.commit()
    except IntegrityError:
        await session.rollback()
        return await _create_race_code(session, name, candidate, addr)
    return await device_view(session, host, access)


async def _create_race_code(session: AsyncSession, name: str, candidate: str, addr: str) -> dict:
    """A concurrent insert lost; name the one thing of the contract that is taken."""
    taken_address = (await session.exec(
        select(DeviceAccess).where(DeviceAccess.address == addr, DeviceAccess.state != "removing")
    )).first()
    if taken_address is not None:
        raise Refused("device_known")
    taken_name = (await session.exec(select(Host).where(
        Host.display_name == name, Host.devices_hidden == False  # noqa: E712
    ))).first()
    if taken_name is not None:
        raise Refused("name_taken")
    raise Refused("device_known")


# ── setup command (PowerShell 5.1) ──────────────────────────────────────────


def _valid_https_base(url: object) -> str | None:
    if not isinstance(url, str):
        return None
    raw = url.strip().rstrip("/")
    if not raw or any(c in raw for c in " \t\r\n'\"`;|&<>\\"):
        return None
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        return None
    if parts.query or parts.fragment:
        return None
    if parts.path not in ("", "/") and not re.fullmatch(r"/[A-Za-z0-9._~/-]*", parts.path):
        return None
    host = parts.hostname
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if not _HOSTNAME.fullmatch(host):
            return None
    if port is not None and not (0 < port < 65536):
        return None
    return raw


def https_base_url() -> str | None:
    try:
        from app.routers import nodes
        entries = nodes.install_base_urls()
    except Exception:  # noqa: BLE001 — no address means no command
        return None
    for entry in entries or []:
        url = entry.get("url") if isinstance(entry, dict) else (entry if isinstance(entry, str) else None)
        if isinstance(url, str) and url.strip().lower().startswith("https://"):
            good = _valid_https_base(url)
            if good is not None:
                return good
    return None


def setup_command(base_url: str, word: str, public_key: str) -> str:
    """The one block a person runs as administrator on a Windows device.

    Address, word and public key are checked against strict forms before they
    are put into single-quoted PowerShell literals. Everything not marked
    MEASURED is new compared with the two scripts measured on Windows 11.
    """
    base = _valid_https_base(base_url)
    if base is None:
        raise ValueError("base url")
    if not _WORD.fullmatch(word or ""):
        raise ValueError("word")
    if not isinstance(public_key, str) or not _PUBKEY.fullmatch(public_key):
        raise ValueError("public key")
    key = canonical_host_key(public_key)
    if key != public_key:
        raise ValueError("public key")
    if not _ACCOUNT.fullmatch(ACCOUNT):
        raise ValueError("account")

    script = """& {
  $ErrorActionPreference = 'Stop'
  $ProgressPreference = 'SilentlyContinue'
  if ($env:SystemRoot -ne 'C:\\Windows') { throw 'Argyelan needs Windows installed in C:\\Windows; this command was not run.' }
  # MEASURED prerequisite: these actions need administrator rights.
  if (-not ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) { throw 'Run this command in an administrator PowerShell.' }
  $name = '__ACCOUNT__'
  $tag = '__TAG__'
  $pub = '__PUB__'
  $word = '__WORD__'
  $base = '__BASE__'
  function Acl { icacls.exe @args | Out-Null; if ($LASTEXITCODE) { throw "icacls $args : $LASTEXITCODE" } }
  function Reparse($p) { $i = Get-Item -LiteralPath $p -Force -ErrorAction SilentlyContinue; return [bool]($i -and ($i.Attributes -band [IO.FileAttributes]::ReparsePoint)) }
  function Von($sid) { Get-CimInstance Win32_Process | Where-Object { try { (Invoke-CimMethod $_ -MethodName GetOwnerSid -ErrorAction Stop).Sid -eq $sid } catch { $false } } }
  $folder = $null  # not $profile: PowerShell has one of its own, never empty
  $u = Get-LocalUser -Name $name -ErrorAction SilentlyContinue
  # Never touch an account of the same name that does not carry our tag (MEASURED rule).
  if ($u -and (($u.Description -as [string]) -notlike "*$tag*")) { throw "An account '$name' exists that Argyelan does not manage; nothing was changed." }
  try {
  if ($u) {
    $sid = $u.SID.Value
    Disable-LocalUser -Name $name
    Von $sid | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    $folder = (Get-ItemProperty "HKLM:\\SOFTWARE\\Microsoft\\Windows NT\\CurrentVersion\\ProfileList\\$sid" -ErrorAction SilentlyContinue).ProfileImagePath
    if ($folder) {
      $ssh = Join-Path $folder '.ssh'
      $keys = Join-Path $ssh 'authorized_keys'
      $hive = Join-Path $folder 'NTUSER.DAT'
      if ((Reparse $folder) -or (Reparse $ssh) -or (Reparse $keys) -or (Reparse $hive)) { throw "The profile, .ssh, authorized_keys or NTUSER.DAT of '$name' is a reparse point; the account is disabled and nothing else was changed." }
    }
  }
  # NOT MEASURED: installing/enabling OpenSSH Server was not in the measured scripts.
  $svc = Get-Service -Name sshd -ErrorAction SilentlyContinue
  if (-not $svc) {
    $cap = Get-WindowsCapability -Online -Name 'OpenSSH.Server*' -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($cap -and $cap.State -ne 'Installed') { Add-WindowsCapability -Online -Name $cap.Name | Out-Null }
    $fw = Get-NetFirewallRule -Name 'OpenSSH-Server-In-TCP' -ErrorAction SilentlyContinue
    if (-not $fw) { New-NetFirewallRule -Name 'OpenSSH-Server-In-TCP' -DisplayName 'OpenSSH Server (sshd)' -Profile Private,Domain -Enabled True -Direction Inbound -Protocol TCP -Action Allow -LocalPort 22 | Out-Null }
    $svc = Get-Service -Name sshd -ErrorAction SilentlyContinue
    if (-not $svc) { throw 'OpenSSH server is still missing after install.' }
  }
  try { $netPublic = @(Get-NetConnectionProfile -ErrorAction Stop | Where-Object { $_.NetworkCategory -eq 'Public' }).Count -gt 0 } catch { $netPublic = $false }
  if ($netPublic) { Write-Host 'The present network is Public; Argyelan adds the SSH rule for Private and Domain only.' }
  Set-Service -Name sshd -StartupType Automatic
  if ($svc.Status -ne 'Running') { Start-Service -Name sshd }
  $hostPub = 'C:\\ProgramData\\ssh\\ssh_host_ed25519_key.pub'
  $until = (Get-Date).AddSeconds(10)
  while (-not (Test-Path -LiteralPath $hostPub) -and (Get-Date) -lt $until) { Start-Sleep -Milliseconds 250 }
  if (-not (Test-Path -LiteralPath $hostPub)) {
    $kg = @(
      (Join-Path $env:SystemRoot 'System32\\OpenSSH\\ssh-keygen.exe')
      (Join-Path $env:ProgramFiles 'OpenSSH\\ssh-keygen.exe')
    ) | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
    if (-not $kg) { throw 'ssh-keygen.exe was not found in the Windows or ProgramFiles OpenSSH folder.' }
    & $kg -A | Out-Null
  }
  if (-not (Test-Path -LiteralPath $hostPub)) { throw "Host key not found: $hostPub" }
  $hostKey = (Get-Content -LiteralPath $hostPub -Raw).Trim()
  # MEASURED account creation basis; NOT MEASURED: renewing an existing marked account.
  $b = New-Object byte[] 24
  [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b)
  $pw = ConvertTo-SecureString ('Aa1!' + [Convert]::ToBase64String($b)) -AsPlainText -Force
  if (-not $u) {
    [void](New-LocalUser -Name $name -Password $pw -Description $tag -UserMayNotChangePassword -PasswordNeverExpires)
  } else {
    Set-LocalUser -Name $name -Password $pw -Description $tag -PasswordNeverExpires $true -UserMayChangePassword $false
  }
  $sid = (Get-LocalUser -Name $name).SID.Value
  # No administrator rights: standard Users only; all other local groups are removed.
  $groupsOk = $true
  Get-LocalGroup | Where-Object { $_.SID.Value -ne 'S-1-5-32-545' } | ForEach-Object {
    $gid = $_.SID
    try {
      $inGroup = @(Get-LocalGroupMember -SID $gid -ErrorAction Stop | Where-Object { $_.SID.Value -eq $sid })
      if ($inGroup.Count) { Remove-LocalGroupMember -SID $gid -Member $name -ErrorAction Stop }
    } catch {
      try {
        Remove-LocalGroupMember -SID $gid -Member $name -ErrorAction Stop
        try {
          $still = @(Get-LocalGroupMember -SID $gid -ErrorAction Stop | Where-Object { $_.SID.Value -eq $sid })
          if ($still.Count) { $groupsOk = $false }
        } catch { }
      } catch { $groupsOk = $false }
    }
  }
  try { $inUsers = @(Get-LocalGroupMember -SID 'S-1-5-32-545' -ErrorAction Stop | Where-Object { $_.SID.Value -eq $sid }) } catch { $inUsers = @() }
  if (-not $inUsers) { try { Add-LocalGroupMember -SID 'S-1-5-32-545' -Member $name -ErrorAction Stop } catch { throw "Argyelan could not put '$name' into the Users group." } }
  if (-not $groupsOk) { throw "Argyelan could not remove '$name' from every other local group." }
  # MEASURED: profile, folder and key file of the account.
  Add-Type -Namespace A -Name Profil -MemberDefinition '[DllImport("userenv.dll", CharSet=CharSet.Unicode)] public static extern int CreateProfile(string sid, string user, System.Text.StringBuilder path, uint size);'
  $reg = "HKLM:\\SOFTWARE\\Microsoft\\Windows NT\\CurrentVersion\\ProfileList\\$sid"
  if (-not $folder) { $folder = (Get-ItemProperty $reg -ErrorAction SilentlyContinue).ProfileImagePath }
  if (-not $folder) {
    $path = New-Object Text.StringBuilder 260
    $hr = [A.Profil]::CreateProfile($sid, $name, $path, 260)
    if ($hr) { throw ('CreateProfile 0x{0:X8}' -f $hr) }
    $folder = $path.ToString()
  }
  $ssh = Join-Path $folder '.ssh'
  $keys = Join-Path $ssh 'authorized_keys'
  $hive = Join-Path $folder 'NTUSER.DAT'
  if ((Reparse $folder) -or (Reparse $ssh) -or (Reparse $keys) -or (Reparse $hive)) { throw "The profile, .ssh, authorized_keys or NTUSER.DAT of '$name' is a reparse point; the account is disabled and nothing else was changed." }
  if ($u) {
    # What cmd runs by itself at every start, set by the account. Through reg.exe, never the registry provider: that
    # one keeps handles, and a hive that stays loaded gives the account an empty stand-in profile, without the key.
    $hku = "HKU\\$sid"
    $loaded = Test-Path -LiteralPath "Registry::HKEY_USERS\\$sid"
    if (-not $loaded) {
      if (-not (Test-Path -LiteralPath $hive)) { throw "The profile hive of '$name' is missing." }
      $hku = "HKU\\ArgRenew-$sid"
      reg.exe load $hku $hive | Out-Null
      if ($LASTEXITCODE -ne 0) { throw "The profile hive of '$name' could not be loaded." }
    }
    $auto = "$hku\\Software\\Microsoft\\Command Processor"
    cmd.exe /c "C:\\Windows\\System32\\reg.exe delete `"$auto`" /f >nul 2>&1"
    cmd.exe /c "C:\\Windows\\System32\\reg.exe query `"$auto`" >nul 2>&1"
    $left = $LASTEXITCODE -eq 0
    if (-not $loaded) {
      reg.exe unload $hku | Out-Null
      if ($LASTEXITCODE -ne 0) { throw "The profile hive of '$name' could not be closed; restart this PC and run the command again." }
    }
    if ($left) { throw "A command that '$name' starts by itself could not be removed." }
    Get-ScheduledTask | Where-Object { $_.Principal.UserId -and ((($_.Principal.UserId -split '[\\\\/]')[-1]) -in @($name, $sid)) } | ForEach-Object { Unregister-ScheduledTask -TaskName $_.TaskName -TaskPath $_.TaskPath -Confirm:$false }
  }
  [void](New-Item -ItemType Directory -Path $ssh -Force)
  if (Test-Path -LiteralPath $keys) { Remove-Item -LiteralPath $keys -Force }
  [IO.File]::WriteAllText($keys, "restrict $pub`n")
  Acl $keys /inheritance:r /grant "*${sid}:F" '*S-1-5-18:F' '*S-1-5-32-544:F' /L
  Acl $keys /setowner "*$sid" /L
  Acl $ssh /setowner "*$sid" /L
  # Before the report: Argyelan signs in with its key while it answers it.
  if ($u) { Enable-LocalUser -Name $name }
  # NOT MEASURED: reporting the host key from the device over HTTPS.
  [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
  $body = @{ word = $word; hostKey = $hostKey } | ConvertTo-Json -Compress
  try {
    $r = Invoke-WebRequest -Uri "$base/api/v1/device-setup/report" -Method Post -ContentType 'application/json' -Body $body -MaximumRedirection 0 -UseBasicParsing -ErrorAction Stop
    $http = [int]$r.StatusCode
    if ($http -lt 200 -or $http -ge 300) { throw "HTTP $http" }
    Write-Host 'Argyelan has the host key.'
  } catch {
    $http = 0
    if ($_.Exception.Response -and $_.Exception.Response.StatusCode) { try { $http = [int]$_.Exception.Response.StatusCode } catch { $http = 0 } }
    if (-not $http -and "$($_.Exception.Message)" -match 'HTTP (\\d{3})') { $http = [int]$Matches[1] }
    if ($http -ge 400 -and $http -lt 500) {
      Write-Host 'This setup command is too old; create a new one in Argyelan and run it.'
    } else {
      try { Set-Clipboard -Value $hostKey } catch { Write-Host "Host key line: $hostKey" }
      Write-Host 'Argyelan could not be reached. The host key line is on the clipboard; paste it into Argyelan under Devices (host key) to finish setup.'
    }
  }
  } catch {
    if ($u) { throw "Argyelan could not renew '$name'; the account stays disabled: $($_.Exception.Message)" }
    throw
  }
}"""
    script = (script.replace('__ACCOUNT__', ACCOUNT).replace('__TAG__', ACCOUNT_MARK)
              .replace('__PUB__', key).replace('__WORD__', word).replace('__BASE__', base))
    if len(script) > 8191:
        logger.warning("setup command is long (%d characters)", len(script))
    return script


async def setup_device(session: AsyncSession, ident: object) -> dict:
    switched_on()
    host = await find_host(session, ident)
    if host is None:
        raise Refused("device_unknown", 404)
    if not valid_slug(host.slug):
        raise Refused("bad_slug")
    if host.devices_hidden:
        raise Refused("device_unknown", 404)
    access = await session.get(DeviceAccess, host.id)
    if access is None:
        raise Refused("device_unknown", 404)
    if access.state == "removing":
        raise Refused("not_ready")
    base = https_base_url()
    if base is None:
        raise Refused("https_needed")
    credential = await session.get(Credential, access.credential_id)
    public, private = _credential_key(credential)
    if public is None:
        credential = _replace_credential_key(credential, host)
        if credential.id is None or credential not in session:
            session.add(credential)
            await session.flush()
            if access.credential_id != credential.id:
                old = await session.get(Credential, access.credential_id)
                access.credential_id = credential.id
                if old is not None:
                    await session.delete(old)
        access.state = "waiting"
        access.removing_since = None
        public, _ = _credential_key(credential)
    if public is None:
        raise Refused("no_key")
    word = secrets.token_urlsafe(WORD_BYTES)
    try:
        command = setup_command(base, word, public)
    except ValueError:
        raise Refused("https_needed") from None
    now = utcnow()
    access.setup_hash = hashlib.sha256(word.encode("utf-8")).hexdigest()
    access.setup_until = now + SETUP_TTL
    access.updated_at = now
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise Refused("device_known") from None
    return {"word": word, "command": command, "setup": access.state}


async def _locked(session: AsyncSession, host_id: uuid.UUID) -> DeviceAccess | None:
    """The access as it is now, held until the commit: what follows is decided on the row, not on an older read."""
    return await session.get(DeviceAccess, host_id, with_for_update=True, populate_existing=True)


async def _write_key_update(session: AsyncSession, host_id: uuid.UUID, host_key: str, state: str) -> bool:
    """Write the key, state, times and void word in one explicit UPDATE. False: the access is gone or being
    removed, and nothing was written; a key that comes in late never takes a removal back."""
    now = utcnow()
    return (await session.execute(
        update(DeviceAccess)
        .where(DeviceAccess.host_id == host_id, DeviceAccess.state != "removing")
        .values(host_key=host_key, host_key_at=now, state=state,
                setup_hash=None, setup_until=None, updated_at=now)
        .returning(DeviceAccess.host_id)
    )).first() is not None


def _expected_of(access: DeviceAccess, *, host_key: str | None = None,
                 state: str | None = None, address: str | None = None) -> dict:
    return {
        "system": access.system,
        "account": access.account,
        "address": access.address if address is None else address,
        "host_key": access.host_key if host_key is None else host_key,
        "credential_id": access.credential_id,
        "state": access.state if state is None else state,
    }


async def _probe_and_store(session: AsyncSession, host_id: uuid.UUID, target: Target, route: str, *,
                          expected: dict, new_address: str | None = None) -> DeviceAccess | None:
    """Check the device and write the result only if the row still holds what the check used."""
    from app.database import release_session

    credential = await session.get(Credential, expected["credential_id"])
    expected = {**expected, "credential_data": credential.encrypted_data if credential is not None else None}
    await release_session(session, route=route)
    try:
        await device_exec.check(target)
        reach = "ok"
    except device_exec.NoKey:
        raise Refused("no_key") from None
    except device_exec.Unreachable as exc:
        reach = exc.why

    now = utcnow()
    values: dict = {"checked_at": now, "check_result": reach, "updated_at": now}
    if reach == "ok" and new_address is not None:
        values["address"] = new_address
    if reach == "ok" and expected["host_key"] and expected["state"] == "waiting":
        values["state"] = "ready"
    cond = [
        DeviceAccess.host_id == host_id,
        DeviceAccess.system == expected["system"],
        DeviceAccess.account == expected["account"],
        DeviceAccess.address == expected["address"],
        DeviceAccess.credential_id == expected["credential_id"],
        DeviceAccess.state == expected["state"],
    ]
    if expected["host_key"] is None:
        cond.append(DeviceAccess.host_key.is_(None))
    else:
        cond.append(DeviceAccess.host_key == expected["host_key"])
    if expected["credential_data"] is None:
        cond.append(~exists().where(Credential.id == expected["credential_id"]))
    else:
        cond.append(exists().where(
            Credential.id == expected["credential_id"],
            Credential.encrypted_data == expected["credential_data"],
        ))
    try:
        hit = (await session.execute(
            update(DeviceAccess).where(*cond).values(**values).returning(DeviceAccess.host_id)
        )).first() is not None
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise Refused("device_known") from None
    q = select(DeviceAccess).where(DeviceAccess.host_id == host_id).execution_options(populate_existing=True)
    return (await session.exec(q)).first()


async def set_host_key(session: AsyncSession, ident: object, line: object, route: str) -> dict:
    switched_on()
    host, _seen = await get_device(session, ident)
    canon = canonical_host_key(line)
    if canon is None:
        raise Refused("bad_host_key" if _seen.state != "removing" else "not_ready")
    access = await _locked(session, host.id)
    if access is None:
        raise Refused("device_unknown", 404)
    if access.state == "removing":
        raise Refused("not_ready")
    changed = access.host_key != canon
    new_state = "waiting" if changed else access.state
    expected = _expected_of(access, host_key=canon, state=new_state)
    target = _target(access.system, access.address, access.account, canon, access.credential_id)
    try:
        if not await _write_key_update(session, host.id, canon, new_state):
            await session.rollback()
            raise Refused("not_ready")
        if changed:
            await end_use(session, host.id, "key_changed")
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise Refused("device_known") from None
    checked = await _probe_and_store(session, host.id, target, route, expected=expected)
    if checked is None:
        raise Refused("device_unknown", 404)
    host = await session.get(Host, host.id)
    return await device_view(session, host, checked, with_visits=False)


async def check_device(session: AsyncSession, ident: object, address: object | None, route: str) -> dict:
    switched_on()
    host, access = await get_device(session, ident)
    expected = _expected_of(access)
    new_address = None
    if address is not None:
        new_address = _clean_address(address)
        await _check_address_free(session, new_address, except_host=host.id)
    target = _target_of(access, address=new_address)
    checked = await _probe_and_store(session, host.id, target, route,
                                     expected=expected, new_address=new_address)
    if checked is None:
        raise Refused("device_unknown", 404)
    host = await session.get(Host, host.id)
    return await device_view(session, host, checked, with_visits=False)


async def lock_device(session: AsyncSession, ident: object, locked: bool | None) -> dict:
    switched_on()
    if not isinstance(locked, bool):
        raise Refused("bad_request", 422)
    host, access = await get_device(session, ident)
    access.locked = locked
    access.updated_at = utcnow()
    if locked:
        await end_use(session, host.id, "locked")
    await session.commit()
    return await device_view(session, host, access)


async def _finalize_removal(session: AsyncSession, host_id: uuid.UUID, *, ignore_holds: bool = False) -> bool:
    """Delete access and key, hide the host; one transaction, race safe."""
    if not ignore_holds:
        held = (await session.exec(
            select(DeviceRun.id).where(DeviceRun.host_id == host_id, DeviceRun.holds.is_(True))
        )).first()
        if held is not None:
            if host_id not in _removal_hold_logged:
                logger.warning("device removal of %s waits for a run that still holds it", host_id)
                _removal_hold_logged.add(host_id)
            return False
    done = await session.execute(
        delete(DeviceAccess).where(DeviceAccess.host_id == host_id, DeviceAccess.state == "removing")
        .returning(DeviceAccess.credential_id)
    )
    row = done.first()
    if row is None:
        await session.rollback()
        return False
    credential_id = row[0]
    host = await session.get(Host, host_id)
    if host is not None:
        host.devices_hidden = True
        host.updated_at = utcnow()
    # The host registry keeps a credential reference of its own; it must not
    # keep a deleted one alive.
    if host is not None and host.ssh_credential_id == credential_id:
        host.ssh_credential_id = None
    credential = await session.get(Credential, credential_id)
    if credential is not None:
        await session.delete(credential)
    await _purge_old_visits(session, host_id)
    await session.commit()
    _removal_hold_logged.discard(host_id)
    return True


async def settle_device(session: AsyncSession, ident: object) -> dict:
    """The person says the device was restarted: unknown runs let it go; running ones refuse."""
    switched_on()
    host, access = await get_device(session, ident)
    running = (await session.exec(
        select(DeviceRun.id).where(DeviceRun.host_id == host.id, DeviceRun.state == "running")
    )).first()
    if running is not None:
        raise Refused("busy")
    affected_q = (select(DeviceVisit.chat_id)
                  .join(DeviceRun, DeviceRun.visit_id == DeviceVisit.id)
                  .where(DeviceRun.host_id == host.id, DeviceRun.state == "unknown",
                         DeviceRun.holds.is_(True), DeviceVisit.host_id == host.id))
    affected = set((await session.exec(affected_q)).all())
    await session.execute(
        update(DeviceRun)
        .where(DeviceRun.host_id == host.id, DeviceRun.state == "unknown",
               DeviceRun.holds.is_(True))
        .values(holds=False)
    )
    await _notify_changed(session, affected)
    await session.commit()
    return await device_view(session, host, access)


async def delete_device(session: AsyncSession, ident: object, *, forget: bool = False) -> dict:
    switched_on()
    host, access = await get_device(session, ident)
    if forget:
        if access.state != "removing":
            access.state = "removing"
            access.removing_since = utcnow()
            access.setup_hash = None
            access.setup_until = None
            await end_use(session, host.id, "removed")
            await session.commit()
        await _finalize_removal(session, host.id, ignore_holds=True)
        _forget_removal_schedule(host.id)
        host = await session.get(Host, host.id)
        return await device_view(session, host, None, with_visits=False)
    never_issued = access.host_key is None
    if access.state != "removing":
        access.state = "removing"
        access.removing_since = utcnow()
        access.setup_hash = None
        access.setup_until = None
        access.updated_at = utcnow()
        await end_use(session, host.id, "removed")
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            raise Refused("device_known") from None
    if never_issued:
        if await _finalize_removal(session, host.id):
            _forget_removal_schedule(host.id)
            host = await session.get(Host, host.id)
            return await device_view(session, host, None, with_visits=False)
        _schedule_removal(host.id, time.monotonic())
    else:
        _forget_removal_schedule(host.id)
    wake_removal()
    return await device_view(session, host, access)


async def list_visits(session: AsyncSession, ident: object, before: str | None) -> dict:
    switched_on()
    host, _access = await get_device(session, ident)
    cutoff = utcnow() - VISIT_KEEP
    q = select(DeviceVisit).where(
        DeviceVisit.host_id == host.id,
        DeviceVisit.created_at >= cutoff,
    )
    if before:
        cursor_time = None
        cursor_id = None
        try:
            cursor_uuid = uuid.UUID(before)
        except ValueError:
            try:
                cursor_time = datetime.fromisoformat(before)
                if cursor_time.tzinfo is None:
                    cursor_time = cursor_time.replace(tzinfo=ensure_aware(utcnow()).tzinfo)
            except ValueError:
                raise Refused("bad_request", 422) from None
            q = q.where(DeviceVisit.created_at < cursor_time)
        else:
            row = await session.get(DeviceVisit, cursor_uuid)
            if row is None or row.host_id != host.id:
                cursor_time = utcnow()
                q = q.where(DeviceVisit.created_at < cursor_time)
            else:
                cursor_time, cursor_id = row.created_at, row.id
                q = q.where(or_(
                    DeviceVisit.created_at < cursor_time,
                    and_(DeviceVisit.created_at == cursor_time, DeviceVisit.id < cursor_id),
                ))
    q = q.order_by(DeviceVisit.created_at.desc(), DeviceVisit.id.desc()).limit(VISIT_PAGE + 1)
    rows = list((await session.exec(q)).all())
    has_more = len(rows) > VISIT_PAGE
    rows = rows[:VISIT_PAGE]
    visits = []
    for v in rows:
        runs = list((await session.exec(
            select(DeviceRun).where(DeviceRun.visit_id == v.id)
            .order_by(DeviceRun.started_at.desc(), DeviceRun.id.desc())
        )).all())
        visits.append(_visit_full(v, runs, host.slug))
    return {
        "visits": visits,
        "hasMore": has_more,
        "nextBefore": str(rows[-1].id) if has_more and rows else None,
    }


# ── the one route without a login ───────────────────────────────────────────


def _no_word() -> Refused:
    return Refused("setup_word_invalid", 404)


async def report_setup(session: AsyncSession, word: object, host_key: object, route: str) -> dict:
    """Redeem one word and pin the reported key, in one atomic step."""
    if not enabled():
        raise _no_word()
    if not isinstance(word, str) or not _WORD.fullmatch(word):
        raise _no_word()
    text = word
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    now = utcnow()
    fetched = await session.execute(
        update(DeviceAccess)
        .where(DeviceAccess.setup_hash == digest,
               DeviceAccess.setup_until > now,
               DeviceAccess.state != "removing")
        .values(setup_hash=None, setup_until=None, updated_at=now)
        .returning(DeviceAccess.host_id)
    )
    row = fetched.first()
    await session.commit()
    if row is None:
        raise _no_word()

    host_id = row[0]
    canon = canonical_host_key(host_key)
    if canon is None:
        raise Refused("bad_host_key")

    access = await _locked(session, host_id)
    if access is None:
        raise _no_word()
    if access.state == "removing":
        return {"ok": True, "setup": access.state, "reach": access.check_result}
    changed = access.host_key != canon
    new_state = "waiting" if changed else access.state
    expected = _expected_of(access, host_key=canon, state=new_state)
    target = _target(access.system, access.address, access.account, canon, access.credential_id)
    try:
        if not await _write_key_update(session, host_id, canon, new_state):
            await session.rollback()
            raise _no_word()
        if changed:
            await end_use(session, host_id, "key_changed")
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise Refused("device_known") from None

    checked = await _probe_and_store(session, host_id, target, route, expected=expected)
    if checked is None:
        return {"ok": True, "setup": "none", "reach": None}
    return {"ok": True, "setup": checked.state, "reach": checked.check_result}


# ── removal in the background ───────────────────────────────────────────────


def _remove_command(account: str) -> str:
    if not _ACCOUNT.fullmatch(account or ""):
        raise ValueError("account")
    return """$ErrorActionPreference = 'Stop'
try {
  $folder = $env:USERPROFILE
  if (-not $folder) { exit 20 }
  $ssh = Join-Path $folder '.ssh'
  if (-not (Test-Path -LiteralPath $ssh)) { exit 0 }
  $item = Get-Item -LiteralPath $ssh -Force -ErrorAction Stop
  if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { exit 21 }
  foreach ($child in @(Get-ChildItem -LiteralPath $ssh -Force -ErrorAction Stop)) {
    Remove-Item -LiteralPath $child.FullName -Recurse -Force -ErrorAction Stop
  }
  if (@(Get-ChildItem -LiteralPath $ssh -Force -ErrorAction Stop).Count -ne 0) { exit 22 }
  exit 0
} catch { exit 23 }"""


async def _reading_of_removing() -> list[dict]:
    from app.database import async_session_maker

    async with async_session_maker() as session:
        rows = (await session.exec(select(DeviceAccess).where(DeviceAccess.state == "removing"))).all()
        out = []
        for access in rows:
            cred = await session.get(Credential, access.credential_id)
            public, _private = _credential_key(cred)
            out.append({
                "host_id": access.host_id, "system": access.system, "address": access.address,
                "account": access.account, "host_key": access.host_key,
                "credential_id": access.credential_id, "public_key": public,
            })
        return out


async def _finalize_in_db(host_id: uuid.UUID) -> bool:
    from app.database import async_session_maker

    async with async_session_maker() as session:
        return await _finalize_removal(session, host_id)


async def removal_round(force: bool = False) -> bool:
    """Try every due device in ``removing`` once. True while one is still removing."""
    if not enabled():
        return False
    items = await _reading_of_removing()
    ids = {item["host_id"] for item in items}
    for stale in list(set(_removal_due) | set(_removal_waits)):
        if stale not in ids:
            _forget_removal_schedule(stale)
    _removal_hold_logged.intersection_update(ids)
    now = time.monotonic()
    still = False
    for item in items:
        host_id = item["host_id"]
        if not force and _removal_due.get(host_id, 0.0) > now:
            still = True
            continue
        if not item["host_key"]:
            try:
                finalized = await _finalize_in_db(host_id)
            except Exception as exc:  # noqa: BLE001
                logger.error("device removal finalize of %s failed: %s", host_id, type(exc).__name__)
                finalized = False
            if finalized:
                _forget_removal_schedule(host_id)
            else:
                _schedule_removal(host_id, now)
                still = True
            continue
        try:
            script = _remove_command(item["account"])
        except ValueError:
            _schedule_removal(host_id, now)
            still = True
            continue
        target = _target(item["system"], item["address"], item["account"],
                         item["host_key"], item["credential_id"])

        async def yes(_pid: int, _started: int) -> bool:
            return True

        stop = asyncio.Event()
        verified = False
        try:
            ended = await device_exec.run(target, script, REMOVE_LIMIT_S, started=yes, stop=stop)
        except device_exec.NoKey:
            verified = False
        except device_exec.Unreachable as exc:
            verified = exc.why == "refused"
        except Exception as exc:  # noqa: BLE001 — one bad device must not stop the round
            logger.warning("device removal of %s failed: %s", host_id, type(exc).__name__)
            verified = False
        else:
            if ended.word == "done" and ended.exit_code == 0:
                # Done is no proof: connect once more; only a refused key finishes.
                try:
                    await device_exec.check(target)
                    verified = False
                except device_exec.NoKey:
                    verified = False
                except device_exec.Unreachable as exc:
                    verified = exc.why == "refused"
                except Exception as exc:  # noqa: BLE001
                    logger.warning("device removal proof of %s failed: %s", host_id, type(exc).__name__)
                    verified = False
        if verified:
            try:
                finalized = await _finalize_in_db(host_id)
            except Exception as exc:  # noqa: BLE001
                logger.error("device removal finalize of %s failed: %s", host_id, type(exc).__name__)
                finalized = False
            if finalized:
                _forget_removal_schedule(host_id)
            else:
                _schedule_removal(host_id, now)
                still = True
        else:
            _schedule_removal(host_id, now)
            still = True
    return still


async def removal_loop(tick_s: float | None = None) -> None:
    """Wait for a wake-up or the next due removal / five idle minutes."""
    while True:
        event = _wake_event()
        event.clear()
        pending = True
        try:
            pending = await removal_round()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.error("device removal round failed: %s", type(exc).__name__)
        if tick_s is not None:
            timeout = tick_s
        elif not pending:
            timeout = REMOVAL_IDLE_S
        else:
            now = time.monotonic()
            due = [t for t in _removal_due.values()]
            timeout = max(0.0, min(due) - now) if due else REMOVAL_WAIT_MIN_S
            timeout = min(timeout, REMOVAL_IDLE_S)
        try:
            await asyncio.wait_for(event.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            pass
