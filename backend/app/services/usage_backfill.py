"""Fill in past usage from Claude Code and omp transcripts (ADR-125/127).

Dry run by default. It re-reads the transcript sources the token harvester
reads, books every answer that is missing, completes 1-hour cache tokens and
prices where they are null/too low, and repairs omp cache-read splits. One
calculation: the harvester's own reading, keys, booking and price functions.

The same planning code produces the dry-run table and the writes. Applying
works in batches, under a row lock for changed rows and the UNIQUE keys for
inserts; a second run changes nothing. A session advisory lock keeps a second
run from starting at the same moment. No paths and no conversation text leave
this module's output.
"""
from __future__ import annotations

import asyncio
import gzip
import json
import logging
import re
import shutil
import subprocess
import sys
import uuid
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, or_, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.chat_record import Chat
from app.models.model_usage import (
    ModelPrice,
    ModelUsageEvent,
    ModelUsageRemoved,
)
from app.models.runtime import Runtime
from app.models.task import Task
from app.services import token_harvester, usage_scope
from app.services.token_harvester import (
    _HEAD_TRANSCRIPT_GLOBS,
    _RUN_ID_RE,
    COST_COLUMNS,
    HOST_CLI_HARNESS,
    OPERATOR_SESSION_HARNESS,
    _build_agent_slug_map,
    _build_task_workspace_map,
    _dispatch_task_for_rec,
    _expand_harvest_path,
    _harness_from_slug,
    _host_home,
    _is_under,
    _load_dispatch_tasks,
    _normalize_workspace_path,
    _parse_ts,
    _place_omp_session_files,
    _provider_from_model,
    _read_head_spec,
    _resolve_task_id,
    _translate_agent_cwd,
    cost_columns,
    harvest_file,
    lead_agent_ids,
    lead_project_dir_name,
    match_price,
    outside_source_paths,
    request_tokens,
)
from app.services.usage_baseline import zone

logger = logging.getLogger(__name__)

#: The oldest transcripts that are complete enough to read.
DEFAULT_SINCE = datetime(2026, 10, 12, tzinfo=UTC)
BATCH = 1_000
_CHUNK = 5_000
_MAX_FILES = 100_000
#: "USBF" + 1; a constant for this one script.
_LOCK_KEY = 0x55534246_0001
_local_lock = asyncio.Lock()
_TOL = 1e-9


class BackfillBusy(RuntimeError):
    """Another backfill run holds the advisory lock."""


class BackupError(RuntimeError):
    """The database dump given to --apply is missing, old, or damaged."""


@dataclass(slots=True)
class SourceFile:
    path: Path
    root: Path | None
    agent_id: uuid.UUID | None
    harness: str
    outside: bool
    expect_agent: bool = False
    cwd_translate_slug: str | None = None
    head: dict[str, Any] | None = None
    program: str = "claude"


@dataclass(slots=True)
class Answer:
    key: Any
    message_id: str | None
    message_uuid: str
    legacy_uuids: list[str]
    uuids: list[str]
    model: str
    ts: datetime
    program: str
    harness: str
    provider: str | None
    session_id: str
    source_file: str
    origin: str
    agent_id: uuid.UUID | None
    task_id: uuid.UUID | None
    head_run_id: str | None
    locality: str | None
    outside: bool
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    cache_write_1h_tokens: int | None
    expect_agent: bool
    task_unresolved: bool
    order: int
    line_count: int = 1


@dataclass(slots=True)
class NewRow:
    message_uuid: str
    message_id: str | None
    model: str
    provider: str | None
    session_id: str
    harness: str
    origin: str
    agent_id: uuid.UUID | None
    task_id: uuid.UUID | None
    head_run_id: str | None
    locality: str | None
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    cache_write_1h_tokens: int | None
    cost: dict[str, float | None]
    ts: datetime
    source_file: str
    box_host_id: uuid.UUID | None
    program: str
    outside: bool


@dataclass
class Bucket:
    rows: int = 0
    usd_booked: float = 0.0
    priced: int = 0
    unpriced: int = 0
    missing_rows: int = 0
    missing_usd: float = 0.0
    missing_unpriced: int = 0
    too_low_rows: int = 0
    too_low_usd: float = 0.0
    price_filled_rows: int = 0
    kept_old_cost_rows: int = 0
    uncertain_1h_rows: int = 0
    right_rows: int = 0
    right_usd: float = 0.0
    right_priced: int = 0
    right_unpriced: int = 0


@dataclass
class Report:
    rows: dict[tuple[str, str, str], Bucket] = field(default_factory=dict)
    models: dict[tuple[str, str, str, str], Bucket] = field(default_factory=dict)
    stats: dict[str, int] = field(default_factory=dict)


@dataclass
class BackfillRun:
    before: Report
    after: Report | None
    applied: dict[str, int]
    stats: dict[str, int]


def _parse_since(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


_USAGE_COPY_RE = re.compile(r'^COPY\s+(?:"?public"?\.)?"?model_usage_events"?\b')


def _parse_usage_copy(lines: Any) -> tuple[bool, int, str, str]:
    first: list[str] = []
    last: deque[str] = deque(maxlen=20)
    found = False
    in_block = False
    count = 0
    for i, line in enumerate(lines):
        if i < 20:
            first.append(line)
        last.append(line)
        stripped = line.rstrip("\r\n")
        if in_block:
            if stripped == r"\.":
                in_block = False
            else:
                count += 1
            continue
        if _USAGE_COPY_RE.match(stripped) and "FROM stdin;" in stripped:
            found = True
            in_block = True
    if in_block:
        raise BackupError("backup model_usage_events data block is incomplete")
    return found, count, "".join(first), "".join(last)


def check_backup(path: str | Path, *, now: datetime | None = None, min_rows: int = 0) -> None:
    """A pg_dump younger than one hour, with a complete model_usage_events block.

    Plain SQL must be gzip-compressed (backup.sh writes it that way); a custom
    format archive is accepted when pg_restore is installed. The dump has to
    have no fewer model_usage_events rows than were booked before the last hour.
    """
    p = Path(path)
    if not p.is_file():
        raise BackupError("backup file is missing")
    now_ts = (now or datetime.now(UTC)).timestamp()
    age = now_ts - p.stat().st_mtime
    if age > 3600:
        raise BackupError("backup file is older than one hour")
    with open(p, "rb") as fh:
        magic = fh.read(5)
    if magic.startswith(b"\x1f\x8b"):
        try:
            with gzip.open(p, "rt", encoding="utf-8", errors="replace") as fh:
                found, count, first, last = _parse_usage_copy(fh)
        except BackupError:
            raise
        except (OSError, EOFError, ValueError) as exc:
            raise BackupError("backup file is damaged or not a gzip pg_dump") from exc
        if "-- PostgreSQL database dump" not in first:
            raise BackupError("backup file has no pg_dump header")
        if "-- PostgreSQL database dump complete" not in last:
            raise BackupError("backup file has no pg_dump completion marker")
        if not found:
            raise BackupError("backup file has no model_usage_events data block")
    else:
        pg_restore = shutil.which("pg_restore")
        if not pg_restore:
            raise BackupError(
                "custom-format dump needs pg_restore; make the right file with: "
                "pg_dump -U <user> <database> | gzip > backup.sql.gz"
            )
        proc = subprocess.run(
            [pg_restore, "-f", "-", "--data-only", "--table=model_usage_events", str(p)],
            capture_output=True, text=True, check=False,
        )
        if proc.returncode != 0:
            raise BackupError("backup file is damaged or not a readable pg_dump archive")
        found, count, _first, _last = _parse_usage_copy(proc.stdout.splitlines(keepends=True))
        if not found:
            raise BackupError("backup file has no model_usage_events data block")
    if count < min_rows:
        raise BackupError(
            f"backup has {count} model_usage_events rows, fewer than {min_rows} booked before the last hour"
        )


async def _backup_min_rows(session: AsyncSession, now: datetime | None) -> int:
    cutoff = (now or datetime.now(UTC)) - timedelta(hours=1)
    stmt = select(func.count()).select_from(ModelUsageEvent).where(
        or_(ModelUsageEvent.harvested_at.is_(None), ModelUsageEvent.harvested_at <= cutoff)
    )
    return int((await session.exec(stmt)).one() or 0)


@asynccontextmanager
async def _exclusive(session: AsyncSession):
    if _local_lock.locked():
        raise BackfillBusy("another backfill run is active")
    await _local_lock.acquire()
    lock_conn: AsyncConnection | None = None
    close_lock_conn = False
    try:
        bind = getattr(session, "bind", None)
        dialect = getattr(getattr(bind, "dialect", None), "name", None)
        if dialect is None:
            dialect = getattr(getattr(session.get_bind(), "dialect", None), "name", None)
        if dialect == "postgresql":
            if isinstance(bind, AsyncEngine):
                lock_conn = await bind.connect()
                close_lock_conn = True
            elif isinstance(bind, AsyncConnection):
                lock_conn = bind
            else:
                lock_conn = await session.connection()
            got = (await lock_conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": _LOCK_KEY})).scalar()
            if not got:
                if close_lock_conn and lock_conn is not None:
                    await lock_conn.close()
                lock_conn = None
                close_lock_conn = False
                raise BackfillBusy("another backfill run is active")
        yield
    finally:
        if lock_conn is not None:
            try:
                await lock_conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": _LOCK_KEY})
                if close_lock_conn:
                    await lock_conn.commit()
            finally:
                if close_lock_conn:
                    await lock_conn.close()
        _local_lock.release()


def _expanded_paths(values: list[str] | None) -> list[str]:
    if values is None:
        from app.config import settings as app_settings

        raw = getattr(app_settings, "token_harvest_paths", ["~/.mc/agents"])
        return [_expand_harvest_path(p) for p in raw]
    return list(values)


async def _sources(
    session: AsyncSession,
    *,
    agent_base_paths: list[str] | None,
    boss_base_paths: list[str] | None,
    heads_root: str | None,
    places_root: str | None,
    agent_slug_map: dict[str, Any] | None,
    task_workspace_map: dict[str, list[dict[str, Any]]] | None,
    machine: bool,
) -> tuple[list[SourceFile], dict[str, Any], dict[str, list[dict[str, Any]]], dict[uuid.UUID, Any]]:
    from app.services.places import place_root

    if agent_base_paths is None:
        agent_base_paths = _expanded_paths(None)
    if machine and boss_base_paths is None:
        boss_base_paths = outside_source_paths()["claude"]
    if heads_root is None:
        from app.config import settings as app_settings

        heads_root = str(getattr(app_settings, "heads_root", _host_home() / ".mc" / "heads"))
    if places_root is None:
        places_root = str(place_root())
    if agent_slug_map is None:
        agent_slug_map = await _build_agent_slug_map(session)
    if task_workspace_map is None:
        task_workspace_map = await _build_task_workspace_map(session)
    place_agents = {
        place_id: legacy_agent_id
        for place_id, legacy_agent_id in (
            await session.exec(select(Chat.place_id, Chat.legacy_agent_id).where(Chat.place_id.is_not(None)))
        ).all()
    }
    found: list[SourceFile] = []
    for base_str in agent_base_paths:
        base = Path(base_str)
        if not base.exists():
            continue
        for pattern, program in (
            ("*/claude-config/projects/**/*.jsonl", "claude"),
            ("*/claude-config/chats/*/projects/**/*.jsonl", "claude"),
            ("*/omp-sessions/**/*.jsonl", "omp"),
        ):
            for path in sorted(base.glob(pattern)):
                try:
                    slug = path.relative_to(base).parts[0]
                except (ValueError, IndexError):
                    slug = "unknown"
                found.append(SourceFile(
                    path=path, root=None, agent_id=agent_slug_map.get(slug),
                    harness=_harness_from_slug(slug), outside=False, expect_agent=True,
                    cwd_translate_slug=slug, program=program,
                ))
    if machine:
        boss_agent_id = next(iter(lead_agent_ids(agent_slug_map)), None)
        for base_str in boss_base_paths or []:
            base = Path(base_str)
            if not base.exists():
                continue
            lead_dir = base / lead_project_dir_name()
            for path in sorted(base.glob("**/*.jsonl")):
                lead = _is_under(path, lead_dir)
                found.append(SourceFile(
                    path=path, root=None, agent_id=boss_agent_id if lead else None,
                    harness=HOST_CLI_HARNESS if lead else OPERATOR_SESSION_HARNESS,
                    outside=True, expect_agent=lead,
                ))
    heads = Path(heads_root)
    if heads.is_dir():
        runs: list[tuple[Path, dict[str, Any]]] = []
        for run_dir in sorted(heads.iterdir()):
            if not _RUN_ID_RE.match(run_dir.name) or not run_dir.is_dir():
                continue
            spec = _read_head_spec(run_dir)
            if spec is None or spec.get("harness") not in _HEAD_TRANSCRIPT_GLOBS:
                continue
            runs.append((run_dir, spec))
        task_ids: set[uuid.UUID] = set()
        for _, spec in runs:
            try:
                task_ids.add(uuid.UUID(str(spec.get("task_id"))))
            except (ValueError, TypeError):
                pass
        existing_tasks: set[uuid.UUID] = set()
        if task_ids:
            existing_tasks = set((await session.exec(select(Task.id).where(Task.id.in_(task_ids)))).all())
        runtimes = {r.slug: r for r in (await session.exec(select(Runtime))).all()}
        from app.services.heads.pairs import is_local

        for run_dir, spec in runs:
            try:
                task_id = uuid.UUID(str(spec.get("task_id")))
            except (ValueError, TypeError):
                task_id = None
            locality = spec.get("locality")
            if locality not in ("local", "cloud"):
                rt = runtimes.get(spec.get("runtime_slug"))
                locality = ("local" if is_local(rt) else "cloud") if rt is not None else None
            head = {
                "task_id": task_id if task_id in existing_tasks else None,
                "head_run_id": run_dir.name,
                "locality": locality,
                "task_missing": task_id is not None and task_id not in existing_tasks,
            }
            harness = f"head-{spec['harness']}"
            for path in sorted(run_dir.glob(_HEAD_TRANSCRIPT_GLOBS[spec["harness"]])):
                found.append(SourceFile(
                    path=path, root=None, agent_id=None, harness=harness, outside=False, head=head,
                    program=spec["harness"],
                ))
    try:
        for place_id, place_dir, path in _place_omp_session_files(Path(places_root)):
            found.append(SourceFile(
                path=path, root=place_dir, agent_id=place_agents.get(place_id),
                harness="omp", outside=False, expect_agent=True, program="omp",
            ))
    except Exception as exc:  # noqa: BLE001 — missing/hostile places root is no source
        logger.debug("places root skipped: %s", type(exc).__name__)
    return found, agent_slug_map, task_workspace_map, place_agents


def _scan_file(source: SourceFile) -> tuple[bool, int]:
    """(unreadable, broken lines) without stopping on either."""
    def bad_lines(fh: Any) -> int:
        bad = 0
        for line in fh:
            if not line.strip():
                continue
            try:
                json.loads(line)
            except (ValueError, TypeError, RecursionError, OverflowError):
                bad += 1
        return bad

    try:
        if source.root is not None:
            fh = token_harvester._open_place_text(source.root, str(source.path))
            if fh is None:
                return True, 0
            with fh:
                return False, bad_lines(fh)
        with open(source.path, "r", encoding="utf-8", errors="replace") as fh:
            return False, bad_lines(fh)
    except OSError:
        return True, 0


def _program_of_row(row: ModelUsageEvent) -> str:
    harness = row.harness or ""
    source = row.source_file or ""
    if harness in ("omp", "head-omp") or "/omp-sessions/" in source:
        return "omp"
    if harness in (OPERATOR_SESSION_HARNESS, HOST_CLI_HARNESS, "head-claude") or "claude-config" in source:
        return "claude"
    return harness or "unknown"


def _model_label(model: Any) -> str:
    return model if isinstance(model, str) and model.strip() else "(unknown model)"


def _week_of(ts: datetime, tzinfo: Any) -> str:
    day = ts.astimezone(tzinfo).date()
    return (day - timedelta(days=day.weekday())).isoformat()


def _cost_for(
    model: str | None,
    ts: datetime,
    source: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int,
    cache_write_1h_tokens: int | None,
    prices: list[ModelPrice],
) -> dict[str, float | None]:
    price = match_price(model, ts, prices, request_tokens(source, input_tokens, cache_read_tokens, cache_write_tokens)) if model else None
    return cost_columns(price, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cache_write_1h_tokens)


def _plan_existing(
    row: ModelUsageEvent,
    answer: Answer,
    prices: list[ModelPrice],
    *,
    legacy_omp_tie: bool = False,
) -> dict[str, Any] | None:
    """The fields that change on an existing row, or None when the row is right."""
    row_ts = row.ts.replace(tzinfo=UTC) if row.ts.tzinfo is None else row.ts
    if legacy_omp_tie:
        if (answer.output_tokens == row.output_tokens and answer.ts > row_ts
                and answer.line_count > 1):
            return None
        if answer.line_count == 1:
            new_in, new_out = answer.input_tokens, row.output_tokens
            new_cr, new_cw = answer.cache_read_tokens, row.cache_write_tokens
            new_1h = row.cache_write_1h_tokens
            new_ts = row_ts
        elif answer.output_tokens == row.output_tokens and answer.ts > row_ts:
            return None
        elif answer.output_tokens >= row.output_tokens:
            new_in, new_out = answer.input_tokens, answer.output_tokens
            new_cr, new_cw = answer.cache_read_tokens, answer.cache_write_tokens
            new_1h = (answer.cache_write_1h_tokens
                      if answer.cache_write_1h_tokens is not None else row.cache_write_1h_tokens)
            new_ts = max(row_ts, answer.ts)
        else:
            new_in, new_out = row.input_tokens, row.output_tokens
            new_cr, new_cw = row.cache_read_tokens, row.cache_write_tokens
            new_1h = row.cache_write_1h_tokens
            new_ts = row_ts
    else:
        take_answer = (answer.output_tokens, answer.ts) >= (row.output_tokens, row_ts)
        if take_answer:
            new_in, new_out = answer.input_tokens, answer.output_tokens
            new_cr, new_cw = answer.cache_read_tokens, answer.cache_write_tokens
            new_1h = answer.cache_write_1h_tokens if answer.cache_write_1h_tokens is not None else row.cache_write_1h_tokens
            new_ts = answer.ts if (answer.output_tokens, answer.ts) > (row.output_tokens, row_ts) else row_ts
        else:
            new_in, new_out = row.input_tokens, row.output_tokens
            new_cr, new_cw = row.cache_read_tokens, row.cache_write_tokens
            new_1h = row.cache_write_1h_tokens
            new_ts = row_ts
    tokens_changed = (
        (new_in, new_out, new_cr, new_cw, new_1h, new_ts)
        != (row.input_tokens, row.output_tokens, row.cache_read_tokens, row.cache_write_tokens,
            row.cache_write_1h_tokens, row_ts)
    )
    model = row.model if isinstance(row.model, str) and row.model.strip() else None
    new_cost = _cost_for(
        model, new_ts, answer.program, new_in, new_out, new_cr, new_cw, new_1h, prices,
    )
    old_cost = row.cost_usd
    new_cost_usd = new_cost["cost_usd"]
    fields: dict[str, Any] = {}
    if row.message_id is None and answer.message_id:
        fields["message_id"] = answer.message_id
    if row.task_id is None and answer.task_id is not None:
        fields["task_id"] = answer.task_id
    if tokens_changed:
        fields.update(input_tokens=new_in, output_tokens=new_out, cache_read_tokens=new_cr,
                      cache_write_tokens=new_cw, cache_write_1h_tokens=new_1h, ts=new_ts)
    need_cost = False
    if new_cost_usd is not None:
        if old_cost is None or new_cost_usd > old_cost + _TOL or tokens_changed:
            need_cost = True
    elif tokens_changed:
        # A booked cost must not silently disappear when no valid price is
        # left now: keep the old amount, clear only the split.
        fields.update({name: None for name in COST_COLUMNS[1:]})
    if need_cost:
        fields.update(new_cost)
    return fields or None


async def _build_answers(
    session: AsyncSession,
    sources: list[SourceFile],
    *,
    since: datetime,
    agent_slug_map: dict[str, Any],
    task_workspace_map: dict[str, list[dict[str, Any]]],
    programs: set[str] | None = None,
) -> tuple[dict[Any, Answer], dict[str, int]]:
    stats = {"files": 0, "unreadable_files": 0, "broken_files": 0, "removed_skipped": 0,
             "missing_no_agent": 0, "missing_no_task": 0, "missing_no_box": 0, "missing_no_session": 0}
    answers: dict[Any, Answer] = {}
    order = 0
    for n, source in enumerate(sources[:_MAX_FILES]):
        stats["files"] += 1
        unreadable, bad = _scan_file(source)
        if unreadable:
            stats["unreadable_files"] += 1
            continue
        if bad:
            stats["broken_files"] += 1
        try:
            records = harvest_file(str(source.path), 0, root=source.root)
        except Exception:  # noqa: BLE001 — one file never stops the rest
            stats["broken_files"] += 1
            continue
        if not records:
            if n % 50 == 49:
                await session.commit()
            continue
        if source.cwd_translate_slug:
            for rec in records:
                rec["cwd"] = _translate_agent_cwd(rec.get("cwd", ""), source.cwd_translate_slug)
        dispatch_tasks = await _load_dispatch_tasks(session, records) if source.head is None else {}
        for rec in records:
            order += 1
            if programs is not None and rec.get("harness") not in programs:
                continue
            ts = _parse_ts(rec.get("timestamp", ""))
            if ts < since:
                continue
            raw_uuid = rec["uuid"]
            if source.outside and rec.get("harness") == "omp":
                event_uuid = usage_scope.line_key(raw_uuid)
                legacy = [raw_uuid]
            else:
                event_uuid = raw_uuid
                legacy = []
            message_key = rec.get("message_key")
            key = ("msg", message_key) if message_key else ("uuid", raw_uuid)
            existing = answers.get(key)
            if existing is not None:
                existing.line_count += 1
                for u in (event_uuid, *legacy):
                    if u not in existing.uuids:
                        existing.uuids.append(u)
                existing.legacy_uuids.extend(x for x in legacy if x not in existing.legacy_uuids)
                if (rec["output_tokens"], ts) < (existing.output_tokens, existing.ts):
                    continue
                # A better line changes only numbers and time; the file the
                # collector booked first keeps the attribution and uuid.
                existing.input_tokens = rec["input_tokens"]
                existing.output_tokens = rec["output_tokens"]
                existing.cache_read_tokens = rec["cache_read_tokens"]
                existing.cache_write_tokens = rec["cache_write_tokens"]
                existing.cache_write_1h_tokens = rec.get("cache_write_1h_tokens")
                existing.ts = ts
                continue
            model = rec["model"]
            provider = rec.get("provider") or _provider_from_model(model)
            if source.outside:
                session_id = usage_scope.session_key(rec["session_id"])
                source_file = usage_scope.file_key(str(source.path))
            else:
                session_id = rec["session_id"]
                source_file = str(source.path)
            if source.head is not None:
                task_id = source.head.get("task_id")
                task_unresolved = bool(source.head.get("task_missing"))
            else:
                task_id = _dispatch_task_for_rec(rec, ts, dispatch_tasks)
                task_unresolved = rec.get("dispatch_task_id") is not None and task_id is None
                if task_id is None:
                    norm = _normalize_workspace_path(rec.get("cwd", ""))
                    candidates = task_workspace_map.get(norm)
                    task_id = _resolve_task_id(candidates, rec.get("git_branch"), ts) if candidates else None
            answer = Answer(
                key=key, message_id=message_key, message_uuid=event_uuid,
                legacy_uuids=list(legacy), uuids=[event_uuid, *legacy],
                model=model, ts=ts, program=rec["harness"], harness=source.harness,
                provider=provider, session_id=session_id, source_file=source_file,
                origin=usage_scope.ORIGIN_TERMINAL if source.outside else usage_scope.ORIGIN_CHAT,
                agent_id=source.agent_id, task_id=task_id,
                head_run_id=source.head.get("head_run_id") if source.head else None,
                locality=source.head.get("locality") if source.head else None,
                outside=source.outside,
                input_tokens=rec["input_tokens"], output_tokens=rec["output_tokens"],
                cache_read_tokens=rec["cache_read_tokens"], cache_write_tokens=rec["cache_write_tokens"],
                cache_write_1h_tokens=rec.get("cache_write_1h_tokens"),
                expect_agent=source.expect_agent, task_unresolved=task_unresolved, order=order,
            )
            answers[key] = answer
        if n % 50 == 49:
            await session.commit()
    await session.commit()
    stats["answers"] = len(answers)
    return answers, stats


async def _resolve(
    session: AsyncSession,
    answers: dict[Any, Answer],
    prices: list[ModelPrice],
    box_map: dict[str, Any],
    *,
    since: datetime,
    legacy_omp_tie: bool = False,
    legacy_source_match: bool = False,
    legacy_no_missing: bool = False,
) -> tuple[dict[uuid.UUID, dict[str, Any]], list[NewRow], dict[uuid.UUID, str], dict[str, int]]:
    updates: dict[uuid.UUID, dict[str, Any]] = {}
    missing: list[NewRow] = []
    matched_program: dict[uuid.UUID, str] = {}
    stats = {"removed_skipped": 0, "missing_rows": 0, "matched_rows": 0,
             "planned_updates": 0, "missing_no_agent": 0,
             "missing_no_task": 0, "missing_no_box": 0, "missing_no_session": 0}
    items = list(answers.values())
    for start in range(0, len(items), _CHUNK):
        chunk = items[start:start + _CHUNK]
        uuids = sorted({u for a in chunk for u in a.uuids})
        mids = sorted({a.message_id for a in chunk if a.message_id})
        removed_uuids: set[str] = set()
        removed_mids: set[str] = set()
        if uuids:
            removed_uuids = set((await session.exec(
                select(ModelUsageRemoved.message_uuid).where(ModelUsageRemoved.message_uuid.in_(uuids))
            )).all())
        if mids:
            removed_mids = set((await session.exec(
                select(ModelUsageRemoved.message_id).where(ModelUsageRemoved.message_id.in_(mids))
            )).all())
        conds = []
        if uuids:
            conds.append(ModelUsageEvent.message_uuid.in_(uuids))
        if mids:
            conds.append(ModelUsageEvent.message_id.in_(mids))
        rows = list((await session.exec(select(ModelUsageEvent).where(or_(*conds)))).all()) if conds else []
        by_mid = {r.message_id: r for r in rows if r.message_id}
        by_uuid = {r.message_uuid: r for r in rows}
        used_rows: set[uuid.UUID] = set()
        for answer in chunk:
            row = by_mid.get(answer.message_id) if answer.message_id else None
            if row is None:
                for u in answer.uuids:
                    if u in by_uuid:
                        row = by_uuid[u]
                        break
            if row is not None and legacy_source_match and row.source_file != answer.source_file:
                row = None
            if row is not None:
                if row.id in used_rows:
                    continue
                used_rows.add(row.id)
                stats["matched_rows"] += 1
                matched_program[row.id] = answer.program
                row_ts = row.ts.replace(tzinfo=UTC) if row.ts.tzinfo is None else row.ts
                if row_ts >= since:
                    fields = _plan_existing(row, answer, prices, legacy_omp_tie=legacy_omp_tie)
                    if fields:
                        updates[row.id] = fields
                continue
            # Removed rows explain a missing row, never an existing one.
            if any(u in removed_uuids for u in answer.uuids) or (
                answer.message_id is not None and answer.message_id in removed_mids
            ):
                stats["removed_skipped"] += 1
                continue
            # missing answer
            if legacy_no_missing or answer.ts < since:
                continue
            model = answer.model
            provider = answer.provider
            cost = _cost_for(
                model, answer.ts, answer.program,
                answer.input_tokens, answer.output_tokens, answer.cache_read_tokens,
                answer.cache_write_tokens, answer.cache_write_1h_tokens, prices,
            )
            locality = answer.locality
            box = None
            if usage_scope.booked_local(provider, locality):
                box = box_map.get(usage_scope.model_key(model)) if model else None
            new = NewRow(
                message_uuid=answer.message_uuid, message_id=answer.message_id,
                model=model, provider=provider, session_id=answer.session_id,
                harness=answer.harness, origin=answer.origin, agent_id=answer.agent_id,
                task_id=answer.task_id, head_run_id=answer.head_run_id, locality=locality,
                input_tokens=answer.input_tokens, output_tokens=answer.output_tokens,
                cache_read_tokens=answer.cache_read_tokens,
                cache_write_tokens=answer.cache_write_tokens,
                cache_write_1h_tokens=answer.cache_write_1h_tokens,
                cost=cost, ts=answer.ts, source_file=answer.source_file,
                box_host_id=box, program=answer.program, outside=answer.outside,
            )
            missing.append(new)
            stats["missing_rows"] += 1
            if answer.expect_agent and answer.agent_id is None:
                stats["missing_no_agent"] += 1
            if answer.task_unresolved:
                stats["missing_no_task"] += 1
            if usage_scope.booked_local(provider, locality) and box is None:
                stats["missing_no_box"] += 1
            if not answer.session_id:
                stats["missing_no_session"] += 1
        await session.commit()
    stats["planned_updates"] = len(updates)
    return updates, missing, matched_program, stats



async def _matched_programs(
    session: AsyncSession, answers: dict[Any, Answer],
) -> dict[uuid.UUID, str]:
    """Row id → program for every row that belongs to a planned answer.

    Used after apply so the post-apply table buckets a corrected/inserted row
    by the same program as the dry run, whatever its raw harness label says.
    """
    out: dict[uuid.UUID, str] = {}
    items = list(answers.values())
    for start in range(0, len(items), _CHUNK):
        chunk = items[start:start + _CHUNK]
        uuids = sorted({u for a in chunk for u in a.uuids})
        mids = sorted({a.message_id for a in chunk if a.message_id})
        conds = []
        if uuids:
            conds.append(ModelUsageEvent.message_uuid.in_(uuids))
        if mids:
            conds.append(ModelUsageEvent.message_id.in_(mids))
        rows = list((await session.exec(select(ModelUsageEvent).where(or_(*conds)))).all()) if conds else []
        by_mid = {r.message_id: r for r in rows if r.message_id}
        by_uuid = {r.message_uuid: r for r in rows}
        for answer in chunk:
            row = by_mid.get(answer.message_id) if answer.message_id else None
            if row is None:
                for u in answer.uuids:
                    if u in by_uuid:
                        row = by_uuid[u]
                        break
            if row is not None:
                out[row.id] = answer.program
        await session.commit()
    return out


def _add_bucket(store: dict, key: Any, *, row: bool = False, cost: float | None = None,
                missing: bool = False, missing_cost: float | None = None,
                right: bool = False, right_cost: float | None = None) -> Bucket:
    b = store.setdefault(key, Bucket())
    if row:
        b.rows += 1
        if cost is None:
            b.unpriced += 1
        else:
            b.priced += 1
            b.usd_booked += cost
    if missing:
        b.missing_rows += 1
        if missing_cost is None:
            b.missing_unpriced += 1
        else:
            b.missing_usd += missing_cost
    if right:
        b.right_rows += 1
        if right_cost is None:
            b.right_unpriced += 1
        else:
            b.right_priced += 1
            b.right_usd += right_cost
    return b


async def _aggregate(
    session: AsyncSession,
    *,
    since: datetime,
    tzinfo: Any,
    updates: dict[uuid.UUID, dict[str, Any]],
    missing: list[NewRow],
    matched_program: dict[uuid.UUID, str],
    prices: list[ModelPrice],
) -> Report:
    report = Report()
    last_id = None
    while True:
        q = select(ModelUsageEvent).where(ModelUsageEvent.ts >= since)
        if last_id is not None:
            q = q.where(ModelUsageEvent.id > last_id)
        rows = list((await session.exec(q.order_by(ModelUsageEvent.id).limit(2000))).all())
        if not rows:
            await session.commit()
            break
        last_id = rows[-1].id
        for row in rows:
            ts = row.ts.replace(tzinfo=UTC) if row.ts.tzinfo is None else row.ts
            week = _week_of(ts, tzinfo)
            scope = "outside" if row.origin == usage_scope.ORIGIN_TERMINAL else "inside"
            program = matched_program.get(row.id) or _program_of_row(row)
            model = _model_label(row.model)
            old_cost = row.cost_usd
            update_fields = updates.get(row.id)
            new_cost = update_fields.get("cost_usd") if update_fields and "cost_usd" in update_fields else old_cost
            key = (week, scope, program)
            mkey = (week, scope, program, model)
            for store, k in ((report.rows, key), (report.models, mkey)):
                _add_bucket(store, k, row=True, cost=old_cost, right=True, right_cost=new_cost)
            if update_fields is not None:
                if old_cost is not None and new_cost is not None and new_cost > old_cost + _TOL:
                    for store, k in ((report.rows, key), (report.models, mkey)):
                        b = store[k]
                        b.too_low_rows += 1
                        b.too_low_usd += new_cost - old_cost
                elif old_cost is None and new_cost is not None:
                    for store, k in ((report.rows, key), (report.models, mkey)):
                        store[k].price_filled_rows += 1
                if (old_cost is not None and "cost_usd" not in update_fields and "cost_fresh_usd" in update_fields
                        and all(update_fields.get(name) is None for name in COST_COLUMNS[1:])):
                    for store, k in ((report.rows, key), (report.models, mkey)):
                        store[k].kept_old_cost_rows += 1
            # A row with an unknown 1-hour share cannot be priced exactly when
            # that share has a higher rate than the 5-minute write.
            projected_1h = (update_fields.get("cache_write_1h_tokens", row.cache_write_1h_tokens)
                            if update_fields is not None else row.cache_write_1h_tokens)
            projected_cw = (update_fields.get("cache_write_tokens", row.cache_write_tokens)
                            if update_fields is not None else row.cache_write_tokens)
            projected_in = (update_fields.get("input_tokens", row.input_tokens)
                            if update_fields is not None else row.input_tokens)
            projected_cr = (update_fields.get("cache_read_tokens", row.cache_read_tokens)
                            if update_fields is not None else row.cache_read_tokens)
            projected_out = (update_fields.get("output_tokens", row.output_tokens)
                             if update_fields is not None else row.output_tokens)
            projected_ts = update_fields.get("ts", ts) if update_fields is not None else ts
            if row.model and projected_1h is None and projected_cw > 0:
                read = request_tokens(row.harness, projected_in, projected_cr, projected_cw)
                price = match_price(row.model, projected_ts, prices, read)
                if price is not None:
                    one = price.get("cache_write_1h_per_mtok")
                    five = price["cache_write_per_mtok"]
                    if one is not None and one > five:
                        c5 = cost_columns(price, projected_in, projected_out,
                                          projected_cr, projected_cw, 0)["cost_usd"]
                        if old_cost is not None and c5 is not None and old_cost <= c5 + _TOL:
                            for store, k in ((report.rows, key), (report.models, mkey)):
                                b = store[k]
                                b.uncertain_1h_rows += 1
                                b.too_low_rows += 1
        await session.commit()
    for nr in missing:
        week = _week_of(nr.ts, tzinfo)
        scope = "outside" if nr.outside else "inside"
        program = nr.program
        model = _model_label(nr.model)
        key = (week, scope, program)
        mkey = (week, scope, program, model)
        cost = nr.cost.get("cost_usd")
        for store, k in ((report.rows, key), (report.models, mkey)):
            _add_bucket(store, k, missing=True, missing_cost=cost, right=True, right_cost=cost)
    report.stats = {}
    return report


def _event_of(nr: NewRow) -> ModelUsageEvent:
    return ModelUsageEvent(
        id=uuid.uuid4(), agent_id=nr.agent_id, task_id=nr.task_id, harness=nr.harness,
        model=nr.model, provider=nr.provider, session_id=nr.session_id,
        message_uuid=nr.message_uuid, message_id=nr.message_id,
        input_tokens=nr.input_tokens, output_tokens=nr.output_tokens,
        cache_read_tokens=nr.cache_read_tokens, cache_write_tokens=nr.cache_write_tokens,
        cache_write_1h_tokens=nr.cache_write_1h_tokens,
        **nr.cost, ts=nr.ts, source_file=nr.source_file, origin=nr.origin,
        head_run_id=nr.head_run_id, locality=nr.locality, box_host_id=nr.box_host_id,
    )


async def _apply_batch(
    session: AsyncSession,
    answers: dict[Any, Answer],
    updates: dict[uuid.UUID, dict[str, Any]],
    missing: list[NewRow],
    prices: list[ModelPrice],
    batch: int,
    *,
    done: dict[str, int] | None = None,
    legacy_omp_tie: bool = False,
) -> dict[str, int]:
    done = done if done is not None else {"updated": 0, "inserted": 0, "skipped": 0}
    done.setdefault("updated", 0)
    done.setdefault("inserted", 0)
    done.setdefault("skipped", 0)
    answer_by_uuid: dict[str, Answer] = {}
    answer_by_mid: dict[str, Answer] = {}
    for a in answers.values():
        for u in a.uuids:
            answer_by_uuid.setdefault(u, a)
        if a.message_id:
            answer_by_mid.setdefault(a.message_id, a)

    def _answer_for(row: ModelUsageEvent) -> Answer | None:
        if row.message_id and row.message_id in answer_by_mid:
            return answer_by_mid[row.message_id]
        if row.message_uuid in answer_by_uuid:
            return answer_by_uuid[row.message_uuid]
        return None

    update_items = list(updates.items())
    for start in range(0, len(update_items), batch):
        chunk = update_items[start:start + batch]
        ids = [row_id for row_id, _ in chunk]
        rows = {
            r.id: r for r in (await session.exec(
                select(ModelUsageEvent).where(ModelUsageEvent.id.in_(ids))
                .with_for_update().order_by(ModelUsageEvent.id)
            )).all()
        }
        for row_id, _fields in chunk:
            row = rows.get(row_id)
            if row is None:
                done["skipped"] += 1
                continue
            a = _answer_for(row)
            if a is None:
                done["skipped"] += 1
                continue
            fields = _plan_existing(row, a, prices, legacy_omp_tie=legacy_omp_tie)
            if not fields:
                done["skipped"] += 1
                continue
            await session.exec(
                update(ModelUsageEvent).where(ModelUsageEvent.id == row_id).values(**fields)
                .execution_options(synchronize_session=False)
            )
            done["updated"] += 1
        await session.commit()

    for start in range(0, len(missing), batch):
        chunk = missing[start:start + batch]
        pairs: list[tuple[NewRow, Answer]] = []
        for nr in chunk:
            a = answer_by_uuid.get(nr.message_uuid) or (
                answer_by_mid.get(nr.message_id) if nr.message_id else None
            )
            if a is not None:
                pairs.append((nr, a))
            else:
                done["skipped"] += 1
        if not pairs:
            continue
        all_uuids = sorted({u for _, a in pairs for u in a.uuids})
        all_mids = sorted({a.message_id for _, a in pairs if a.message_id})
        removed_uuids: set[str] = set()
        removed_mids: set[str] = set()
        if all_uuids:
            removed_uuids = set((await session.exec(
                select(ModelUsageRemoved.message_uuid).where(ModelUsageRemoved.message_uuid.in_(all_uuids))
            )).all())
        if all_mids:
            removed_mids = set((await session.exec(
                select(ModelUsageRemoved.message_id).where(ModelUsageRemoved.message_id.in_(all_mids))
            )).all())
        conds = []
        if all_uuids:
            conds.append(ModelUsageEvent.message_uuid.in_(all_uuids))
        if all_mids:
            conds.append(ModelUsageEvent.message_id.in_(all_mids))
        rows = list((await session.exec(
            select(ModelUsageEvent).where(or_(*conds))
            .with_for_update().order_by(ModelUsageEvent.id)
        )).all()) if conds else []
        by_mid = {r.message_id: r for r in rows if r.message_id}
        by_uuid = {r.message_uuid: r for r in rows}
        for nr, a in pairs:
            row = by_mid.get(a.message_id) if a.message_id else None
            if row is None:
                for u in a.uuids:
                    if u in by_uuid:
                        row = by_uuid[u]
                        break
            if row is not None:
                fields = _plan_existing(row, a, prices, legacy_omp_tie=legacy_omp_tie)
                if fields:
                    await session.exec(
                        update(ModelUsageEvent).where(ModelUsageEvent.id == row.id).values(**fields)
                        .execution_options(synchronize_session=False)
                    )
                    done["updated"] += 1
                else:
                    done["skipped"] += 1
                continue
            # Admin removal may have happened meanwhile: never bring it back.
            if any(u in removed_uuids for u in a.uuids) or (
                a.message_id is not None and a.message_id in removed_mids
            ):
                done["skipped"] += 1
                continue
            try:
                async with session.begin_nested():
                    session.add(_event_of(nr))
                    await session.flush()
                done["inserted"] += 1
            except IntegrityError:
                # A worker booked the same answer meanwhile: raise if needed.
                conditions = [ModelUsageEvent.message_uuid.in_(a.uuids)]
                if a.message_id:
                    conditions.append(ModelUsageEvent.message_id == a.message_id)
                row = (await session.exec(
                    select(ModelUsageEvent).where(or_(*conditions))
                    .with_for_update().order_by(ModelUsageEvent.id)
                )).first()
                if row is not None:
                    fields = _plan_existing(row, a, prices, legacy_omp_tie=legacy_omp_tie)
                    if fields:
                        await session.exec(
                            update(ModelUsageEvent).where(ModelUsageEvent.id == row.id).values(**fields)
                            .execution_options(synchronize_session=False)
                        )
                        done["updated"] += 1
                    else:
                        done["skipped"] += 1
                else:
                    done["skipped"] += 1
        await session.commit()
    return done


async def run_backfill(
    session: AsyncSession,
    *,
    apply: bool = False,
    backup: str | Path | None = None,
    since: datetime = DEFAULT_SINCE,
    tz: str = "UTC",
    now: datetime | None = None,
    agent_base_paths: list[str] | None = None,
    boss_base_paths: list[str] | None = None,
    heads_root: str | None = None,
    places_root: str | None = None,
    agent_slug_map: dict[str, Any] | None = None,
    task_workspace_map: dict[str, list[dict[str, Any]]] | None = None,
    batch: int = BATCH,
    require_backup: bool = True,
    programs: set[str] | None = None,
    machine: bool | None = None,
    legacy_omp_tie: bool = False,
    legacy_source_match: bool = False,
    legacy_no_missing: bool = False,
) -> BackfillRun:
    tzinfo = zone(tz)
    if apply and require_backup and backup is None:
        raise BackupError("--apply needs --backup <file>")
    if apply and backup is not None:
        min_rows = await _backup_min_rows(session, now)
        await session.commit()
        check_backup(backup, now=now, min_rows=min_rows)
    machine_on = await usage_scope.machine_enabled(session) if machine is None else bool(machine)
    async with _exclusive(session):
        sources, slug_map, workspace_map, _places = await _sources(
            session, agent_base_paths=agent_base_paths, boss_base_paths=boss_base_paths,
            heads_root=heads_root, places_root=places_root,
            agent_slug_map=agent_slug_map, task_workspace_map=task_workspace_map,
            machine=machine_on,
        )
        if programs is not None:
            sources = [s for s in sources if s.program in programs]
        prices = list((await session.exec(select(ModelPrice))).all())
        for one in prices:
            session.expunge(one)  # read after the writes too, when the session has let go of its rows
        box_map = await usage_scope.box_map(session)
        answers, plan_stats = await _build_answers(
            session, sources, since=since, agent_slug_map=slug_map, task_workspace_map=workspace_map,
            programs=programs,
        )
        plan_stats["machine_off"] = int(not machine_on)
        updates, missing, matched_program, resolve_stats = await _resolve(
            session, answers, prices, box_map, since=since, legacy_omp_tie=legacy_omp_tie,
            legacy_source_match=legacy_source_match, legacy_no_missing=legacy_no_missing,
        )
        before = await _aggregate(
            session, since=since, tzinfo=tzinfo, updates=updates, missing=missing,
            matched_program=matched_program, prices=prices,
        )
        before.stats = {**plan_stats, **resolve_stats, "skipped": 0}
        if not apply:
            return BackfillRun(
                before=before, after=None,
                applied={"updated": 0, "inserted": 0, "skipped": 0}, stats=before.stats,
            )
        applied = {"updated": 0, "inserted": 0, "skipped": 0}
        try:
            await _apply_batch(
                session, answers, updates, missing, prices, batch,
                done=applied, legacy_omp_tie=legacy_omp_tie,
            )
        except BaseException as exc:
            print(
                f"backfill stopped: updated={applied['updated']} inserted={applied['inserted']} "
                f"skipped={applied['skipped']} ({type(exc).__name__})",
                file=sys.stderr,
            )
            raise
        before.stats["skipped"] = applied["skipped"]
        session.expire_all()
        final_program = await _matched_programs(session, answers)
        after = await _aggregate(
            session, since=since, tzinfo=tzinfo, updates={}, missing=[],
            matched_program=final_program, prices=prices,
        )
        after.stats = before.stats
        return BackfillRun(before=before, after=after, applied=applied, stats=before.stats)


def _money(value: float, uncertain: int) -> str:
    if uncertain:
        return f"{value:.2f} + ?" if value else "?"
    return f"{value:.2f}"


def render_report(report: Report, *, model_table: bool = False) -> str:
    if model_table:
        head = ("| Week | Scope | Program | Model | Booked today USD | Missing rows | Missing USD "
                "| Priced too low rows | Priced too low USD | Right afterwards USD | Notes |")
    else:
        head = ("| Week | Scope | Program | Booked today USD | Missing rows | Missing USD "
                "| Priced too low rows | Priced too low USD | Right afterwards USD | Notes |")
    lines = [head, "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|"]
    items = report.models if model_table else report.rows
    if model_table:
        rows = [(*k, b) for k, b in sorted(items.items())]
    else:
        rows = [(*k, b) for k, b in sorted(items.items())]
    for key in rows:
        if model_table:
            week, scope, program, model, b = key
        else:
            week, scope, program, b = key
            model = None
        notes = []
        if b.kept_old_cost_rows:
            notes.append(f"{b.kept_old_cost_rows} rows kept old cost, split null (no price)")
        if b.uncertain_1h_rows:
            notes.append(f"{b.uncertain_1h_rows} rows priced too low; 1h share unknown")
        if b.unpriced:
            notes.append(f"{b.unpriced} booked rows without price")
        if b.missing_unpriced:
            notes.append(f"{b.missing_unpriced} missing rows without price")
        if b.right_unpriced:
            notes.append(f"{b.right_unpriced} rows without price afterwards")
        note = "; ".join(notes) or "-"
        low_usd = _money(b.too_low_usd, b.uncertain_1h_rows)
        missing_usd = _money(b.missing_usd, 0)
        right_usd = _money(b.right_usd, 0)
        if model_table:
            lines.append(f"| {week} | {scope} | {program} | {model} | {b.usd_booked:.2f} | {b.missing_rows} "
                         f"| {missing_usd} | {b.too_low_rows} | {low_usd} | {right_usd} | {note} |")
        else:
            lines.append(f"| {week} | {scope} | {program} | {b.usd_booked:.2f} | {b.missing_rows} "
                         f"| {missing_usd} | {b.too_low_rows} | {low_usd} | {right_usd} | {note} |")
    if not rows:
        if model_table:
            lines.append("| - | - | - | - | 0.00 | 0 | 0.00 | 0 | 0.00 | 0.00 | - |")
        else:
            lines.append("| - | - | - | 0.00 | 0 | 0.00 | 0 | 0.00 | 0.00 | - |")
    stats = report.stats
    if stats:
        lines.append("")
        machine_note = " machine=off (host folders left out)" if stats.get("machine_off") else " machine=on"
        lines.append(
            f"files={stats.get('files', 0)} unreadable={stats.get('unreadable_files', 0)} "
            f"broken={stats.get('broken_files', 0)} removed_skipped={stats.get('removed_skipped', 0)} "
            f"skipped={stats.get('skipped', 0)} "
            f"missing_without_agent={stats.get('missing_no_agent', 0)} "
            f"missing_without_task={stats.get('missing_no_task', 0)} "
            f"missing_without_box={stats.get('missing_no_box', 0)} "
            f"missing_without_session={stats.get('missing_no_session', 0)}{machine_note}"
        )
    return "\n".join(lines)


def format_report(run: BackfillRun, tz: str) -> str:
    parts = [f"Week table ({tz})", render_report(run.before), "", f"Model table ({tz})", render_report(run.before, model_table=True)]
    if run.after is not None:
        parts += ["", f"After apply ({tz})", render_report(run.after), "", "Model table after apply", render_report(run.after, model_table=True)]
    return "\n".join(parts)
