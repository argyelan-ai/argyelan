"""Token Harvester — reads JSONL transcripts and writes model_usage_events.

Data sources:
  - ~/.mc/agents/{slug}/claude-config/projects/**/*.jsonl (cli-bridge + hermes,
    Claude Code JSONL schema — type=="assistant") and
    ~/.mc/agents/{slug}/claude-config/chats/<chat id>/projects/**/*.jsonl (the
    agent's further chats: each runs with its own CLAUDE_CONFIG_DIR, see
    claude_chat_runner.transcript_path)
  - ~/.mc/agents/{slug}/omp-sessions/**/*.jsonl (omp headless harness, ADR-045 —
    e.g. Sparky on Qwen/Spark. Distinct schema — type=="message", see
    parse_transcript_line)
  - ~/.claude/projects/**/*.jsonl (host Claude Code: shared by the lead agent
    and the operator's own interactive sessions. Only the lead's own project
    dir — the Claude Code encoding of its working dir, lead_checkout_path() —
    is booked on the lead; every other session is the operator's own usage
    (agent_id NULL, harness OPERATOR_SESSION_HARNESS))
  - ~/.grok/logs/unified.jsonl (Grok Build CLI, ADR-066 host harness — append-only
    structured log, only "shell.turn.inference_done" lines carry usage; joined
    against ~/.grok/sessions/<urlenc-cwd>/<sid>/summary.json for model/cwd and
    .../prompt_history.jsonl for task_id, see _harvest_grok)
  - ~/.hermes/state.db (Hermes host harness — sqlite session ledger, never
    opened live; copied to a temp dir first, see _harvest_hermes)
  - <heads_root>/<run_id>/omp-sessions/*.jsonl and
    <heads_root>/<run_id>/claude-config/projects/**/*.jsonl (head runs,
    docs/specs/head-launcher.md — attributed from the run's spec.json, see
    _harvest_heads)

Dedup key: one row per ANSWER. Claude Code writes one answer of the API as
several lines (one per content block), each with its own `uuid` and the usage
of the whole answer, so counting lines counted most answers two or three
times. The key is ``message.id`` plus ``requestId`` where the provider sends
one (`message_key`), unique across all files in
``model_usage_events.message_id``; the line with the highest output is
booked, on a tie the last one (`_book_answers`). The line uuid stays UNIQUE
and is the only key of lines without a message.id. This replaces the old rule
"message.id has 1042+ collisions, never dedupe on that": those were the lines
of one answer and copies of lines in resumed sessions, not different answers
(docs/decisions/123-each-answer-counts-once.md).
omp lines carry no top-level uuid at
all (only a collision-prone top-level 8-hex `id`) — their dedup key is
synthesized as ``{session_id}:{message.responseId or id}`` where session_id
comes from the JSONL filename stem ``<ts>_<uuid>`` (omp writes one file per
session, no sessionId field in the line itself) and responseId (a chatcmpl-* id from the backing
API) is preferred over the collision-prone short id when present. The stored
``session_id`` column of an omp row, in contrast, is the bare session uuid
(omp_chat.session_id_for) — the value the chat side keeps as
native_session_id, so usage joins usage -> session -> chat for every harness.
Idempotent: can run over the same files any number of times.
Offset resume: harvest_state stores processed_lines → only reads new lines.

Scope (services/usage_scope.py): the agent folders and head runs are
Argyelan's own traffic and always read (``origin`` "chat"). Chats with a place
of their own (ADR-121) are Argyelan's own chats as well: only omp's own session
files directly in ``~/.mc/places/<place id>/omp/<cwd>/`` and one level deeper
for a helper's session in ``<cwd>/<session>/`` are read — below the place
folder without following links — booked as ``origin`` chat with harness
``omp``. The host sources
— ~/.claude/projects, Grok, Hermes — are outside Argyelan: read only while
"count everything on this machine" is on, every line of them, booked with
``origin`` "terminal" under keyed hashes instead of file paths and session
ids (``usage_scope.file_key`` / ``session_key``), and never named in a log.
"""
from __future__ import annotations

import asyncio
import fnmatch
import io
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import and_, bindparam, or_, update
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.model_usage import (
    ModelPrice,
    ModelUsageEvent,
    ModelUsageHarvestState,
    ModelUsageRemoved,
)
from app.services import usage_scope
from app.services.transcript_task_marker import (
    ROLE_WORK,
    line_may_name_task,
    task_marker,
    task_marker_role,
)

# Extracts the MC dispatch task_id out of a "[MC DISPATCH] task_id=<uuid> ..."
# prompt (Grok prompt_history.jsonl, Hermes first user message).
_TASK_ID_RE = re.compile(r"task_id=([0-9a-f-]{36})")

# Grace window added to a task's completed_at when checking whether an
# event's ts falls "inside" the task's active lifetime (agents keep writing
# transcript lines briefly after PATCH status: done/review).
_TASK_WINDOW_GRACE = timedelta(hours=1)

logger = logging.getLogger("mc.token_harvester")
_warned_read_errors: set[str] = set()

# Harness tag for the operator's own interactive Claude Code sessions on the
# host (agent_id NULL). They share ~/.claude/projects with the lead agent but
# are not the lead's usage — the cost views show them as their own bucket.
OPERATOR_SESSION_HARNESS = "operator-session"
# Harness tag of the lead's own host Claude Code rows (and other host agents).
HOST_CLI_HARNESS = "host"

# ── MC workspace indicators (operator MC work vs. private sessions) ────────
# Paths/branches that point to an MC context → counted (lead or operator)
_MC_CWD_MARKERS = [
    "mission-control",  # main repo
    "/.mc/",            # agent workspaces under ~/.mc/
]
_MC_BRANCH_PREFIX = "task/"


# ── Pure helper functions (testable without a DB) ─────────────────────────

#: Token columns are 32-bit integers; anything larger is hostile garbage.
_MAX_TOKEN_COUNT = 10**9
#: Plain text fields a transcript line must fit into (further bound below).
_MAX_TEXT = 1024
_MAX_CWD_TEXT = 4096
_MAX_TIMESTAMP_TEXT = 64
#: Timestamps outside this range are not a real session's time.
_MIN_TS_YEAR = 2000
_MAX_TS_YEAR = 2100


def _plain_text(value: Any, max_len: int = _MAX_TEXT, *, allow_empty: bool = False) -> bool:
    """A string of sane length without NUL/control or lone surrogates."""
    if not isinstance(value, str) or len(value) > max_len:
        return False
    if not value and not allow_empty:
        return False
    for ch in value:
        code = ord(ch)
        if code < 32 or code == 127 or 0xD800 <= code <= 0xDFFF:
            return False
    return True


def _token_count(value: Any) -> bool:
    """A whole number from 0 to the 32-bit token bound (never a bool/float)."""
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and 0 <= value <= _MAX_TOKEN_COUNT
    )


def _usage_token(usage: dict[str, Any], key: str) -> int | None:
    """The count under ``key``; not there or ``null`` is 0, anything else that
    is no sane whole number is None (the line is skipped)."""
    value = usage.get(key)
    if value is None:
        return 0
    return value if _token_count(value) else None


def _valid_timestamp(value: Any) -> bool:
    if not _plain_text(value, _MAX_TIMESTAMP_TEXT, allow_empty=True):
        return False
    if not value:
        return True
    try:
        text = value[:-1] + "+00:00" if value.endswith("Z") else value
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        utc = dt.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError, OSError):
        return False
    return _MIN_TS_YEAR <= utc.year <= _MAX_TS_YEAR


def _valid_record(rec: dict[str, Any]) -> bool:
    """Every field the harvester writes is of the expected, bounded shape."""
    if not isinstance(rec, dict):
        return False
    if not _plain_text(rec.get("uuid"), 2048):
        return False
    if not _plain_text(rec.get("session_id", ""), _MAX_TEXT, allow_empty=True):
        return False
    if not _plain_text(rec.get("model"), _MAX_TEXT):
        return False
    provider = rec.get("provider")
    if provider is not None and provider != "" and not _plain_text(provider, _MAX_TEXT):
        return False
    if not _valid_timestamp(rec.get("timestamp", "")):
        return False
    cwd = rec.get("cwd")
    if cwd is not None and not _plain_text(cwd, _MAX_CWD_TEXT, allow_empty=True):
        return False
    branch = rec.get("git_branch")
    if branch is not None and not _plain_text(branch, _MAX_TEXT, allow_empty=True):
        return False
    msg_id = rec.get("msg_id")
    if msg_id is not None and not _plain_text(msg_id, _MAX_TEXT, allow_empty=True):
        return False
    message_key = rec.get("message_key")
    if message_key is not None and not _plain_text(message_key, 2048, allow_empty=True):
        return False
    for key in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"):
        if not _token_count(rec.get(key)):
            return False
    if "omp_self_split" in rec and not isinstance(rec["omp_self_split"], bool):
        return False
    return True


def parse_transcript_line(line: str, session_id: str | None = None) -> dict[str, Any] | None:
    """Parses one JSONL line from either a Claude Code or an omp transcript.

    Dispatches on the top-level ``type`` field:
    - ``"assistant"`` → Claude Code schema (nested message.model/message.usage,
      top-level uuid).
    - ``"message"`` → omp schema (ADR-045 headless harness — model/provider/
      usage nested under message, camelCase usage keys, no top-level uuid).
    - ``"model_usage"`` → omp's own model calls that no message shows (a line
      about a job, the choice of the thinking level), the same fields flat.
    Anything else (user lines, unknown types, invalid JSON) → None.

    Args:
        line: One raw JSONL line.
        session_id: Only consulted for omp lines (which have no sessionId
            field of their own) — the caller derives it from the JSONL
            filename via ``_derive_omp_session_id`` and passes it through so
            the dedup key can be namespaced per session. Ignored for Claude
            Code lines, which carry their own ``sessionId``.

    Returns a normalized dict, or None if the line is filtered out.
    """
    try:
        d = json.loads(line)
        if not isinstance(d, dict):
            return None
        msg_type = d.get("type")
        if msg_type == "assistant":
            rec = _parse_claude_line(d)
        elif msg_type == "message":
            rec = _parse_omp_line(d, session_id)
        elif msg_type == "model_usage":
            # A call of omp's own beside the conversation: the line is the message.
            rec = _parse_omp_line({**d, "message": {**d, "role": "assistant"}}, session_id)
        else:
            return None
        return rec if rec is not None and _valid_record(rec) else None
    except (ValueError, TypeError, AttributeError, KeyError, RecursionError, OverflowError):
        return None


def message_key(message_id: Any, request_id: Any) -> str | None:
    """The answer key of a Claude Code line: ``<message.id>|<requestId>``, or
    ``<message.id>`` when the provider behind Claude Code sends no requestId
    (measured: minimax and GLM never do, Claude always does)."""
    if not message_id or not isinstance(message_id, str):
        return None
    if not _plain_text(message_id, _MAX_TEXT):
        return None
    if request_id and isinstance(request_id, str):
        if not _plain_text(request_id, _MAX_TEXT):
            return None
        return f"{message_id}|{request_id}"
    if request_id is not None and not isinstance(request_id, str) and request_id != "":
        return None
    return message_id


def _one_hour_tokens(usage: dict[str, Any], cache_write: int) -> int:
    """How many of the ``cache_write`` tokens are kept for one hour. A line
    that says nothing sane about it still counts: 0, and never above the sum."""
    creation = usage.get("cache_creation")
    value = creation.get("ephemeral_1h_input_tokens") if isinstance(creation, dict) else None
    return min(value, cache_write) if _token_count(value) else 0


def _parse_claude_line(d: dict[str, Any]) -> dict[str, Any] | None:
    """Parses a Claude Code transcript line (``type == "assistant"``).

    Filters:
    - Only when message.usage is present
    - Only when message.model is present and NOT '<synthetic>'
    - Only when a top-level uuid is present
    """
    msg_uuid = d.get("uuid")
    if not msg_uuid:
        return None

    message = d.get("message")
    if not isinstance(message, dict):
        return None

    usage = message.get("usage")
    if not isinstance(usage, dict):
        return None

    model = message.get("model")
    if not isinstance(model, str) or not model:
        return None
    if "<synthetic>" in model:
        return None
    cache_read = _usage_token(usage, "cache_read_input_tokens")
    cache_write = _usage_token(usage, "cache_creation_input_tokens")
    input_tokens = _usage_token(usage, "input_tokens")
    output_tokens = _usage_token(usage, "output_tokens")
    if None in (cache_read, cache_write, input_tokens, output_tokens):
        return None

    return {
        "uuid": msg_uuid,
        "msg_id": message.get("id"),
        # The answer this line belongs to (None: no message.id, book by uuid).
        "message_key": message_key(message.get("id"), d.get("requestId")),
        "session_id": d.get("sessionId", ""),
        "timestamp": d.get("timestamp", ""),
        "cwd": d.get("cwd", ""),
        "git_branch": d.get("gitBranch"),
        "model": model,
        "harness": "claude",
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read,
        "cache_write_tokens": cache_write,
        "cache_write_1h_tokens": _one_hour_tokens(usage, cache_write),
    }


def _parse_omp_line(d: dict[str, Any], session_id: str | None) -> dict[str, Any] | None:
    """Parses an omp transcript line (``type == "message"``, ADR-045).

    Real sample (Sparky/Qwen on Spark, 2026-07-15, verified in-container —
    everything except type/id/parentId/timestamp lives INSIDE ``message``,
    not top-level — an earlier revision of this function got that wrong from
    a misread sample and silently harvested 0 events)::

        {"type":"message","id":"74f7a91e","parentId":"54c8d3f0",
         "timestamp":"2026-07-15T16:29:37.102Z",
         "message":{"role":"assistant","content":[...],
           "api":"openai-completions","provider":"mc-openai",
           "model":"Qwen/Qwen3.6-35B-A3B-FP8",
           "usage":{"input":28848,"output":135,"cacheRead":0,"cacheWrite":0,
             "totalTokens":28983,
             "cost":{"input":0.004,...,"total":0.0042}},
           "stopReason":"toolUse","timestamp":1784132972177,
           "responseId":"chatcmpl-915e3d69480ffb2c", ...}}

    Filters:
    - Only when message.role == "assistant"
    - Only when message.usage is present
    - Only when a model is present (message.model, falls back to a top-level
      model if a future omp version ever puts it there)

    Dedup key: omp has no top-level uuid. ``message.responseId`` (a full
    chatcmpl-* id from the backing API) is far less collision-prone than the
    top-level ``id`` (8 hex, generated per omp turn, collides across
    sessions) — preferred when present, with ``id`` as fallback. Since one
    JSONL file == one omp session, the caller-supplied session_id namespaces
    it: ``{session_id}:{responseId or id}``.

    Cost: omp's own `usage.cost` reflects a generic per-token price table
    baked into the omp binary — not Mark's actual cost, which for a local
    Spark/vLLM model is $0. We deliberately ignore it and let the existing
    ModelPrice-based pipeline (match_price/_compute_cost_usd, applied
    uniformly to every harness in _process_jsonl_file) decide: no matching
    price row → cost_usd stays NULL, same as any other unlisted model.
    """
    message = d.get("message")
    if not isinstance(message, dict):
        return None
    if message.get("role") != "assistant":
        return None

    usage = message.get("usage")
    if not isinstance(usage, dict):
        return None

    model = message.get("model")
    if model is None or model == "":
        model = d.get("model")
    if not _plain_text(model, _MAX_TEXT):
        return None

    short_id = d.get("id")
    if not _plain_text(short_id, _MAX_TEXT):
        return None
    response_id = message.get("responseId")
    if response_id not in (None, ""):
        if not _plain_text(response_id, _MAX_TEXT):
            return None
    dedup_id = response_id or short_id

    provider = message.get("provider")
    if provider is None or provider == "":
        provider = d.get("provider")
    if provider in (None, ""):
        provider = None
    elif not _plain_text(provider, _MAX_TEXT):
        return None

    input_tokens = _usage_token(usage, "input")
    output_tokens = _usage_token(usage, "output")
    cache_read = _usage_token(usage, "cacheRead")
    cache_write = _usage_token(usage, "cacheWrite")
    if None in (input_tokens, output_tokens, cache_read, cache_write):
        return None
    # Did the line say itself what came from the cache? Then input is only the
    # fresh part (split_omp_context).
    self_split = bool(cache_read or cache_write)

    sess = session_id or ""
    msg_uuid = f"{sess}:{dedup_id}"

    return {
        "uuid": msg_uuid,
        "msg_id": short_id,  # omp: collision-prone short id, never a key
        "session_id": sess,
        "timestamp": d.get("timestamp", ""),
        "cwd": d.get("cwd", ""),
        "git_branch": d.get("gitBranch"),
        "model": model,
        "harness": "omp",
        "provider": provider,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read,
        "cache_write_tokens": cache_write,
        "omp_self_split": self_split,
    }


def _derive_omp_session_id(path: str) -> str:
    """omp writes one JSONL file per session — the filename (minus the
    extension) is the natural session id, e.g.
    ``2026-07-15T16-29-31-091Z_019f669c-....jsonl``. Only consulted by
    ``_parse_omp_line``; Claude Code lines carry their own sessionId field
    and ignore this."""
    return Path(path).stem


def split_omp_context(input_tokens: int, prev_input_tokens: int) -> tuple[int, int]:
    """(fresh_input, cache_read) of an omp call that reported no cache, after
    another one that reported none.

    Decided per line, as omp writes both kinds, also within one session (an
    engine that did not report its cache for a while, September):
    - A line with ``cacheRead`` or ``cacheWrite`` says its own split: booked as
      it says.
    - A line without, right after one that reported: a real cache miss, all
      fresh. (The first line of a stretch without reports looks the same and
      counts as fresh too.)
    - A line without, after another without: ``input`` is the ENTIRE prompt
      with the cached part unreported. Taking it 1:1 made an omp worker look
      ~100x more expensive than a Claude worker. So:
          fresh_input = max(0, input - input_prev)
          cache_read  = min(input, input_prev)
      The first call of a session (prev=0) is all fresh. A shrinking context
      (compaction) yields fresh=0 / cache=input, never a negative delta.
    """
    fresh = max(0, input_tokens - prev_input_tokens)
    cached = min(input_tokens, prev_input_tokens)
    return fresh, cached


def _open_place_text(root: Path, path: str) -> io.TextIOWrapper | None:
    """Open a place file through ``open_below`` and hold the size cap on the
    opened descriptor (the file may have grown since the search). A file over
    the cap is skipped, logging the place id only."""
    from app.services.open_below import open_below

    raw = open_below(root, Path(path))
    try:
        if os.fstat(raw.fileno()).st_size > _PLACE_FILE_MAX_BYTES:
            raw.close()
            logger.warning(
                "token_harvester: place %s session file exceeds %d bytes; skipped",
                root.name, _PLACE_FILE_MAX_BYTES,
            )
            return None
    except BaseException:
        raw.close()
        raise
    return io.TextIOWrapper(raw, encoding="utf-8", errors="replace")


def harvest_file(
    path: str, processed_lines: int = 0, *, root: Path | None = None, stopped: list[int] | None = None
) -> list[dict[str, Any]]:
    """Reads a JSONL file from `processed_lines` onward and returns parsed records.

    Lines filtered out by parse_transcript_line (user, synthetic, etc.) are
    skipped. The dedup logic (same uuid) lives at the DB insert — harvest_file
    returns all parsed records unfiltered.

    Args:
        path: Absolute path to the JSONL file.
        processed_lines: Number of lines already read (offset resume).
        root: when the file belongs to a place, its place folder; the file is
            opened with ``open_below`` (no link followed).

    Returns:
        List of parsed records (may contain duplicate uuids → DB does the dedup).
    """
    records: list[dict[str, Any]] = []
    session_id = _derive_omp_session_id(path)
    # The dedup key above keeps the full stem (existing rows and
    # backfill_omp_token_deltas match on it); the stored session_id is the
    # bare uuid the chat side uses as native_session_id. Lazy: omp_chat
    # imports this module.
    from app.services.omp_chat import session_id_for

    chat_session_id = session_id_for(Path(path))
    # The task this session works on, as the transcript itself names it
    # (dispatch prompt ``**Task ID:** <uuid>`` in a user turn, or the omp
    # bridge's ``taskId`` header) — stamped onto every record as
    # ``dispatch_task_id``. Per line, not per file: one session can receive
    # several dispatches in a row. Lines before the offset count too (the
    # dispatch is usually the first user turn, long harvested). An ACP retry
    # session has no dispatch in omp's own file — its bridge copy's header
    # names the task from the start. A review / QA dispatch names the task
    # the session only checks: it ends the previous task and bills nothing
    # (those turns fall back to the cwd match) — else a long-lived reviewer
    # session would keep billing the reviewed task.
    current_task = _bridge_copy_task_id(path)
    # omp JSONL carries the cwd ONLY on the `type:"session"` header line —
    # message lines have none. Without this fallback every omp event stays
    # cwd-less and thus invisible to task attribution (bench #18).
    # The header position is NOT fixed (in practice: `title` line first,
    # session usually line 2) → check every line with a substring guard.
    header_cwd = ""
    # A call that reports no cache is compared with the call before it
    # (split_omp_context), INCLUDING lines before the offset-resume point.
    omp_prev_input = 0
    omp_prev_reported = False
    lines_seen = 0
    try:
        if root is not None:
            f = _open_place_text(root, path)
            if f is None:
                return records
        else:
            f = open(path, "r", encoding="utf-8", errors="replace")
        with f:
            for i, line in enumerate(f):
                lines_seen = i + 1
                line = line.strip()
                if not line:
                    continue
                try:
                    # Always evaluate the header line — also on offset resume,
                    # where i < processed_lines would otherwise skip it unread.
                    if not header_cwd and '"type":"session"' in line:
                        try:
                            head = json.loads(line)
                        except (json.JSONDecodeError, ValueError, TypeError, RecursionError):
                            head = None
                        if isinstance(head, dict) and head.get("type") == "session":
                            cwd = head.get("cwd")
                            if cwd is None:
                                cwd = ""
                            if _plain_text(cwd, _MAX_CWD_TEXT, allow_empty=True):
                                header_cwd = cwd
                    if line_may_name_task(line):
                        try:
                            obj = json.loads(line)
                        except (json.JSONDecodeError, ValueError, TypeError, RecursionError):
                            obj = None
                        try:
                            marked = task_marker_role(obj) if isinstance(obj, dict) else None
                        except (TypeError, ValueError, AttributeError, RecursionError):
                            marked = None
                        if marked:
                            task_id, role = marked
                            current_task = task_id if role == ROLE_WORK else None
                    rec = parse_transcript_line(line, session_id=session_id)
                    if rec is None:
                        continue
                    if rec.get("harness") == "omp":
                        raw_input = rec["input_tokens"]
                        reported = rec.pop("omp_self_split")
                        if not reported and not omp_prev_reported:
                            rec["input_tokens"], rec["cache_read_tokens"] = split_omp_context(
                                raw_input, omp_prev_input)
                        omp_prev_input, omp_prev_reported = raw_input, reported
                        rec["session_id"] = chat_session_id
                    if i < processed_lines:
                        continue
                    if not rec.get("cwd"):
                        rec["cwd"] = header_cwd
                    rec["dispatch_task_id"] = current_task
                    records.append(rec)
                except Exception:  # noqa: BLE001 — one hostile line never stops the file
                    continue
    except OSError as e:
        if stopped is not None:
            stopped.append(max(processed_lines, lines_seen))
        # No path: it may name a folder outside Argyelan (usage_scope).
        if path not in _warned_read_errors:
            _warned_read_errors.add(path)
            logger.warning("harvest_file: OS error: %s", e.strerror)
    else:
        _warned_read_errors.discard(path)
    return records


def _bridge_copy_task_id(path: str) -> str | None:
    """``taskId`` from the header of the omp bridge's display copy of the
    same session (``<folder>/.mc/`` or, for old copies, beside omp's file —
    ``omp_chat.session_files``), or ``None``.

    omp's own file never carries ``taskId``; only the bridge sink of the task
    path writes it. Read only for files under ``omp-sessions`` and only the
    first lines of each copy (the header is line 1)."""
    if "omp-sessions" not in Path(path).parts:
        return None
    # Lazy: omp_chat imports this module (``_host_home``).
    from app.services.omp_chat import session_files

    own = Path(path)
    try:
        siblings = session_files(own)
    except OSError:
        return None
    for sibling in siblings:
        if sibling == own:
            continue
        try:
            with open(sibling, "r", encoding="utf-8", errors="replace") as f:
                for _, line in zip(range(5), f):
                    if '"taskId"' not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except (json.JSONDecodeError, ValueError):
                        continue
                    marker = task_marker(obj) if isinstance(obj, dict) else None
                    if marker:
                        return marker
        except OSError:
            continue
    return None


# ── Grok Build CLI source (ADR-066 host harness, Bench #18 PR1) ────────────


def parse_grok_line(line: str) -> dict[str, Any] | None:
    """Parses one line of ~/.grok/logs/unified.jsonl.

    Only ``msg == "shell.turn.inference_done"`` lines carry usage — the vast
    majority of unified.jsonl lines are unrelated structured-log noise and
    are filtered out here (same idea as parse_transcript_line's type dispatch).

    Real sample (verified against the live file, 2026-07-10)::

        {"ts":"2026-07-10T21:02:09.251Z","src":"shell","pid":41213,"lvl":"info",
         "sid":"019f4dd6-6505-7510-b05c-b6dfc47a2c2d","msg":"shell.turn.inference_done",
         "ctx":{"loop_index":1,"model_elapsed_ms":1493,"prompt_tokens":18609,
                "cached_prompt_tokens":6016,"completion_tokens":35,
                "reasoning_tokens":27,"tokens_per_sec":48.2}}

    Token math (OpenAI convention — cached_prompt_tokens is a SUBSET of
    prompt_tokens, reasoning_tokens is a SUBSET of completion_tokens):
        input_tokens = prompt_tokens - cached_prompt_tokens (floor 0)
        cache_read_tokens = cached_prompt_tokens
        cache_write_tokens = 0 (Grok/xAI has no cache-write billing concept)
        output_tokens = completion_tokens

    No model/cwd/task_id here — those need the sid→summary.json /
    sid→prompt_history.jsonl join, done once per harvest run by the caller.
    """
    try:
        d = json.loads(line)
    except (json.JSONDecodeError, ValueError):
        return None

    if d.get("msg") != "shell.turn.inference_done":
        return None

    sid = d.get("sid")
    ts = d.get("ts")
    ctx = d.get("ctx")
    if not sid or not ts or not ctx:
        return None

    loop_index = ctx.get("loop_index")
    if loop_index is None:
        return None

    prompt_tokens = ctx.get("prompt_tokens", 0) or 0
    cached_prompt_tokens = ctx.get("cached_prompt_tokens", 0) or 0
    completion_tokens = ctx.get("completion_tokens", 0) or 0

    return {
        "uuid": f"grok:{sid}:{ts}:{loop_index}",
        "sid": sid,
        "timestamp": ts,
        "input_tokens": max(prompt_tokens - cached_prompt_tokens, 0),
        "output_tokens": completion_tokens,
        "cache_read_tokens": cached_prompt_tokens,
        "cache_write_tokens": 0,
    }


def harvest_grok_file(path: str, processed_lines: int = 0, *, stopped: list[int] | None = None) -> list[dict[str, Any]]:
    """Reads unified.jsonl from `processed_lines` onward (offset resume,
    same convention as harvest_file — reuses model_usage_harvest_state)."""
    records: list[dict[str, Any]] = []
    lines_seen = 0
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for i, line in enumerate(f):
                lines_seen = i + 1
                if i < processed_lines:
                    continue
                line = line.strip()
                if not line:
                    continue
                rec = parse_grok_line(line)
                if rec is not None:
                    records.append(rec)
    except OSError as e:
        if stopped is not None:
            stopped.append(max(processed_lines, lines_seen))
        key = f"grok:{path}"
        if key not in _warned_read_errors:
            _warned_read_errors.add(key)
            logger.warning("harvest_grok_file: OS error: %s", e.strerror)
    else:
        _warned_read_errors.discard(f"grok:{path}")
    return records


def _build_grok_session_index(sessions_base: str) -> dict[str, dict[str, Any]]:
    """{sid: {"model": ..., "cwd": ...}} from every summary.json under
    sessions_base (``~/.grok/sessions/<urlenc-cwd>/<sid>/summary.json``).
    Built once per harvest run — cheap (globs, small JSON files) compared to
    re-globbing per event."""
    index: dict[str, dict[str, Any]] = {}
    base = Path(sessions_base)
    if not base.exists():
        return index
    for summary_path in base.glob("*/*/summary.json"):
        try:
            data = json.loads(summary_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        info = data.get("info") or {}
        sid = info.get("id") or summary_path.parent.name
        model = data.get("current_model_id")
        cwd = info.get("cwd")
        if not sid or not model:
            continue
        index[sid] = {"model": model, "cwd": cwd or ""}
    return index


def _extract_task_id(text_: str) -> uuid.UUID | None:
    """Extracts a ``task_id=<uuid>`` reference from dispatch-message text
    (Grok prompt_history.jsonl prompts, Hermes first user message). Returns
    None (never guesses) if the regex doesn't match or the match isn't a
    parseable UUID."""
    m = _TASK_ID_RE.search(text_ or "")
    if not m:
        return None
    try:
        return uuid.UUID(m.group(1))
    except ValueError:
        return None


def _build_grok_task_index(sessions_base: str) -> dict[str, uuid.UUID]:
    """{sid: task_id} from every prompt_history.jsonl under sessions_base
    (one file per cwd-dir, shared by all sessions in that cwd — lines are
    ``{"session_id": ..., "prompt": "[MC DISPATCH] task_id=<uuid> ..."}``)."""
    index: dict[str, uuid.UUID] = {}
    base = Path(sessions_base)
    if not base.exists():
        return index
    for history_path in base.glob("*/prompt_history.jsonl"):
        try:
            with open(history_path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        d = json.loads(line)
                    except (json.JSONDecodeError, ValueError):
                        continue
                    sid = d.get("session_id")
                    prompt = d.get("prompt") or ""
                    if not sid or sid in index:
                        continue
                    task_id = _extract_task_id(prompt)
                    if task_id is not None:
                        index[sid] = task_id
        except OSError:
            continue
    return index


def match_price(
    model: str,
    ts: datetime,
    prices: list[ModelPrice],
    prompt_tokens: int | None = None,
) -> dict[str, float] | None:
    """Finds the best price for a model at time ts.

    ``prompt_tokens``: what the one request read (fresh + cache read + cache
    write). None = no single request is known: only prices for every size.

    Matching logic:
    1. Only prices with valid_from <= ts, and prompt_over_tokens < prompt_tokens
    2. fnmatch glob on model_pattern ("*" at 0 USD is no price)
    3. Higher priority wins; on equal priority: newer valid_from, then the
       higher prompt_over_tokens

    Returns a dict with the price fields, or None if there's no match.
    """
    candidates: list[ModelPrice] = []
    for price in prices:
        # Time filter: only prices that were valid at time ts
        valid_from = price.valid_from
        if valid_from.tzinfo is None:
            valid_from = valid_from.replace(tzinfo=timezone.utc)
        ts_aware = ts if ts.tzinfo is not None else ts.replace(tzinfo=timezone.utc)
        if valid_from > ts_aware:
            continue
        if price.prompt_over_tokens and (prompt_tokens is None or prompt_tokens <= price.prompt_over_tokens):
            continue
        # The seeded catch-all row ("*" at 0 USD) is not a price: an unknown
        # model has to stay visible as unpriced (cost NULL). Free models have
        # their own 0 rows; a "*" row somebody gave a real price counts.
        if price.model_pattern == "*" and not (
            price.input_per_mtok or price.output_per_mtok
            or price.cache_read_per_mtok or price.cache_write_per_mtok
            or price.cache_write_1h_per_mtok
        ):
            continue
        # Glob match
        if fnmatch.fnmatch(model, price.model_pattern):
            candidates.append(price)

    if not candidates:
        return None

    # Sort: priority DESC, valid_from DESC (newest first), prompt_over_tokens DESC
    candidates.sort(key=lambda p: (p.priority, p.valid_from, p.prompt_over_tokens or 0), reverse=True)
    best = candidates[0]

    return {
        "input_per_mtok": best.input_per_mtok,
        "output_per_mtok": best.output_per_mtok,
        "cache_read_per_mtok": best.cache_read_per_mtok,
        "cache_write_per_mtok": best.cache_write_per_mtok,
        "cache_write_1h_per_mtok": (
            best.cache_write_per_mtok if best.cache_write_1h_per_mtok is None else best.cache_write_1h_per_mtok
        ),
    }


def _compute_cost_usd(
    price_info: dict[str, float],
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int,
    cache_write_1h_tokens: int | None = None,
) -> float:
    """Computes cost_usd from price info and token counts. To store a cost use
    ``cost_columns``: it returns the split that belongs to it as well."""
    one_hour = cache_write_1h_tokens or 0
    return (
        input_tokens * price_info["input_per_mtok"]
        + output_tokens * price_info["output_per_mtok"]
        + cache_read_tokens * price_info["cache_read_per_mtok"]
        + (cache_write_tokens - one_hour) * price_info["cache_write_per_mtok"]
        + one_hour * price_info.get("cache_write_1h_per_mtok", price_info["cache_write_per_mtok"])
    ) / 1_000_000.0


#: What an answer cost and of what (ADR-127): written together, never one alone.
COST_COLUMNS = (
    "cost_usd",
    "cost_fresh_usd",
    "cost_cache_read_usd",
    "cost_cache_write_5m_usd",
    "cost_cache_write_1h_usd",
)


def cost_columns(
    price_info: dict[str, float] | None,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int,
    cache_write_1h_tokens: int | None = None,
) -> dict[str, float | None]:
    """The cost of one answer and its split by kind, as columns of
    ``model_usage_events``. No price: all None. The written answer is
    ``cost_usd`` minus the four others."""
    if price_info is None:
        return dict.fromkeys(COST_COLUMNS)
    one_hour = cache_write_1h_tokens or 0
    return {
        "cost_usd": _compute_cost_usd(
            price_info, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, one_hour),
        "cost_fresh_usd": _compute_cost_usd(price_info, input_tokens, 0, 0, 0),
        "cost_cache_read_usd": _compute_cost_usd(price_info, 0, 0, cache_read_tokens, 0),
        "cost_cache_write_5m_usd": _compute_cost_usd(price_info, 0, 0, 0, cache_write_tokens - one_hour),
        "cost_cache_write_1h_usd": _compute_cost_usd(price_info, 0, 0, 0, one_hour, one_hour),
    }


# One row of these sources is a whole session, not one request: its size says
# nothing about the size of a request, so it takes the price for every size.
_SESSION_ROW_SOURCES = frozenset({"hermes"})


def request_tokens(source: str, input_tokens: int, cache_read_tokens: int, cache_write_tokens: int) -> int | None:
    """What the request behind a row read, for ``match_price``; None when the
    row is no single request."""
    if source in _SESSION_ROW_SOURCES:
        return None
    return input_tokens + cache_read_tokens + cache_write_tokens


async def recompute_event_costs(
    session: AsyncSession,
    from_ts: datetime | None = None,
    *,
    apply: bool = True,
    batch: int = 5_000,
) -> int:
    """Brings ``cost_usd`` and its split by kind in line with the price table
    and returns how many rows cost something else. Commits per batch: a run
    that stops half way is finished by the next one.

    A model without a price: a 0 left behind by the old "*" fallback becomes
    NULL (unpriced); any other stored cost stays, there is nothing to put in
    its place, and nobody knows its split (NULL).
    """
    prices = list((await session.exec(select(ModelPrice))).all())
    by_model: dict[str, list[ModelPrice]] = {}
    changed = 0
    last_id: uuid.UUID | None = None
    while True:
        query = select(
            ModelUsageEvent.id,
            ModelUsageEvent.model,
            ModelUsageEvent.ts,
            ModelUsageEvent.input_tokens,
            ModelUsageEvent.output_tokens,
            ModelUsageEvent.cache_read_tokens,
            ModelUsageEvent.cache_write_tokens,
            ModelUsageEvent.cache_write_1h_tokens,
            ModelUsageEvent.harness,
            *(getattr(ModelUsageEvent, name) for name in COST_COLUMNS),
        )
        if from_ts is not None:
            query = query.where(ModelUsageEvent.ts >= from_ts)
        if last_id is not None:
            query = query.where(ModelUsageEvent.id > last_id)
        rows = (await session.exec(query.order_by(ModelUsageEvent.id).limit(batch))).all()
        if not rows:
            return changed
        last_id = rows[-1].id
        updates = []
        for row in rows:
            if row.model not in by_model:
                by_model[row.model] = [p for p in prices if fnmatch.fnmatch(row.model, p.model_pattern)]
            price = match_price(
                row.model,
                row.ts,
                by_model[row.model],
                request_tokens(row.harness, row.input_tokens, row.cache_read_tokens, row.cache_write_tokens),
            )
            new = cost_columns(
                price,
                row.input_tokens,
                row.output_tokens,
                row.cache_read_tokens,
                row.cache_write_tokens,
                row.cache_write_1h_tokens,
            )
            if price is None:
                new["cost_usd"] = row.cost_usd or None
            if any(value != getattr(row, name) for name, value in new.items()):
                changed += new["cost_usd"] != row.cost_usd
                updates.append({"row_id": row.id, **{f"new_{name}": value for name, value in new.items()}})
        if updates and apply:
            await (await session.connection()).execute(
                update(ModelUsageEvent.__table__)
                .where(ModelUsageEvent.__table__.c.id == bindparam("row_id"))
                .values({name: bindparam(f"new_{name}") for name in COST_COLUMNS}),
                updates,
            )
            await session.commit()


# Kept word for word (pinned by tests/test_usage_scope.py): it is the content
# gate of the lead chat (transcript_chat.transcript_allowed). The harvester no
# longer calls it — what it counts follows the usage-scope switch instead.
def _should_attribute_boss_path(cwd: str, git_branch: str | None) -> bool:
    """Decides whether a host ~/.claude line looks like MC work.

    MC criteria (OR):
    1. cwd contains an MC workspace marker (mission-control, /.mc/)
    2. gitBranch starts with 'task/'

    ANYTHING ELSE → private session → SKIP.

    This is a privacy filter, NOT the lead attribution: the harvester books
    a line on the lead only when it comes from the lead's own project dir
    (lead_project_dir_name); MC-looking lines from any other dir are the
    operator's own sessions. transcript_chat reuses it as the fail-closed
    gate for the lead's chat.
    """
    if git_branch and git_branch.startswith(_MC_BRANCH_PREFIX):
        return True
    for marker in _MC_CWD_MARKERS:
        if marker in cwd:
            return True
    return False


def _harness_from_slug(slug: str) -> str:
    """Derives the harness type from the agent slug."""
    if slug == "sparky":
        return "sparky"
    # Host agents
    if slug in ("hermes", "boss-host", "boss", "jarvis"):
        return "host"
    return "cli-bridge"


def _provider_from_model(model: str) -> str:
    """Derives the provider name from the model string (heuristic)."""
    m = model.lower()
    if "claude" in m:
        return "anthropic"
    if ":" in m or "qwen2.5-coder" in m or "llama" in m or "mistral" in m:  # model-catalog: allow (reads an already known model name, does not pick one)
        # Format "model:tag" = ollama
        return "ollama"
    if "/" in m:
        # Format "Organization/model-name" = lmstudio / vllm
        return "lmstudio"
    return "unknown"


def _parse_ts(ts_str: str) -> datetime:
    """Parses an ISO-8601 timestamp into an aware datetime."""
    try:
        # Python 3.11+ fromisoformat understands 'Z' as UTC
        if ts_str.endswith("Z"):
            ts_str = ts_str[:-1] + "+00:00"
        dt = datetime.fromisoformat(ts_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (ValueError, AttributeError):
        return datetime.now(timezone.utc)


# ── Main harvest logic ─────────────────────────────────────────────────────


def _host_home() -> Path:
    """Host HOME — in the container via HOME_HOST (PR #137 pattern), else expanduser.

    The transcript mounts live under the absolute HOST path
    (/Users/.../.mc, /Users/.../.claude); ~ in the container points to /home/mcuser.
    """
    return Path(os.environ.get("HOME_HOST") or Path.home())


def encode_cwd(cwd: str) -> str:
    """Replicates Claude Code's own project-directory name encoding: every
    non-alphanumeric character (including path separators and dots) becomes
    a literal '-'. Verified against a real session dir name, see tests."""
    return re.sub(r"[^a-zA-Z0-9]", "-", cwd)


def lead_checkout_path(home: Path | None = None) -> str:
    """The lead host agent's working directory: the stable host-agent checkout
    maintained by docker/shared/ensure-checkout.sh (MC_CHECKOUT_PATH, same
    default). Resolved at call time so HOME_HOST changes are honoured;
    ``home`` overrides the host home for the default and for a leading ``~``.

    A configured value is normalised (``~`` → the HOST home, not the
    container's; trailing slash and ``..`` segments dropped) because Claude
    Code names the project dir after the absolute cwd. Symlinks are NOT
    resolved: the value is a host path that need not exist inside the
    backend container, so it must already be the real path on the host.

    Limit: only sessions started IN this dir count as the lead. Should the
    lead ever start ``claude`` in a worktree below its checkout, that gets
    its own project dir and would be booked as an operator session.
    """
    from app.config import settings as app_settings

    host_home = home or _host_home()
    configured = (getattr(app_settings, "mc_checkout_path", "") or "").strip()
    if configured:
        if configured == "~" or configured.startswith("~/"):
            configured = str(host_home) + configured[1:]
        return os.path.normpath(configured)
    return str(host_home / ".mc" / "checkouts" / "mission-control")


def lead_agent_ids(agent_slug_map: dict[str, Any]) -> list[Any]:
    """Ids of the lead agent(s): every agent whose slug starts with "boss", in
    map order. The harvester books new lead rows on the first one; the
    re-attribution treats all of them as lead rows (historical rows may sit on
    any). One rule for both, so they cannot drift."""
    return [aid for slug, aid in agent_slug_map.items() if slug.startswith("boss")]


_warned_missing_lead_dirs: set[str] = set()


def _warn_if_lead_dir_missing(base: Path, lead_dir: Path) -> None:
    """Once per process and dir: the lead's project dir is absent although
    ~/.claude/projects has sessions. Most likely MC_CHECKOUT_PATH differs
    between the backend (.env) and the host agent's own launch environment —
    then every lead row would silently land in the operator bucket."""
    key = str(lead_dir)
    if key in _warned_missing_lead_dirs or lead_dir.exists():
        return
    try:
        has_sessions = any(p.is_dir() for p in base.iterdir())
    except OSError:
        return
    if not has_sessions:
        return
    _warned_missing_lead_dirs.add(key)
    # No path in the message: it would carry the host's home folder.
    logger.warning(
        "token_harvester: the lead's session dir was not found under the host's "
        "Claude Code projects — host Claude Code usage is booked as operator "
        "sessions. Check that MC_CHECKOUT_PATH is the same for the backend and the "
        "host agents (empty = %s).",
        "~/.mc/checkouts/mission-control",
    )


def lead_project_dir_name(checkout: str | None = None) -> str:
    """Name of the lead's Claude Code project dir under ~/.claude/projects."""
    return encode_cwd(checkout if checkout is not None else lead_checkout_path())


def _is_under(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def is_outside_state_key(key: str, paths: dict[str, Any] | None = None) -> bool:
    """A harvest-state key of a source outside Argyelan: the hashed key, or
    the plain path such a source was stored under before (a file below a host
    Claude Code root, Grok's log, the Hermes ledger)."""
    if key.startswith(usage_scope.TERMINAL_KEY_PREFIX):
        return True
    paths = paths or outside_source_paths()
    roots = [root.rstrip("/") + "/" for root in paths["claude"]]
    return key in (paths["grok"], paths["hermes"]) or any(key.startswith(r) for r in roots)


def outside_source_paths() -> dict[str, Any]:
    """Default locations of the sources outside Argyelan (read only while the
    usage-scope switch is on): host Claude Code project roots, Grok's log and
    session folders, the Hermes ledger."""
    from app.config import settings as app_settings

    return {
        "claude": [str(_host_home() / ".claude/projects")],
        "grok": _expand_harvest_path(
            getattr(app_settings, "grok_harvest_path", "~/.grok/logs/unified.jsonl")
        ),
        "grok_sessions": _expand_harvest_path(
            getattr(app_settings, "grok_sessions_path", "~/.grok/sessions")
        ),
        "hermes": _expand_harvest_path(
            getattr(app_settings, "hermes_state_db_path", "~/.hermes/state.db")
        ),
    }


def _expand_harvest_path(p: str) -> str:
    if p.startswith("~"):
        return str(_host_home() / p.lstrip("~/").lstrip("/"))
    return str(Path(p).expanduser())


def _slugify_agent_name(name: str) -> str:
    """Same slug convention as docker_agent_sync._agent_slug."""
    return name.lower().replace(" ", "-")


def _translate_agent_cwd(cwd: str, slug: str) -> str:
    """Rewrites a container-side cwd (``/workspace/...``) to the host path
    the DB actually stores on ``tasks.workspace_path``.

    cli-bridge agents write JSONL transcripts with the cwd they see inside
    their own container (``/workspace`` — the mount target of their
    ``~/.mc/workspaces/<slug>`` bind mount, see docker-compose.agents.yml).
    ``_resolve_task_for_rec`` compares against host paths, so without this
    rewrite every cli-bridge/sparky event's cwd match fails and task_id stays
    NULL forever. Inverse of ``dispatch._container_workspace_path``.

    Non-``/workspace`` cwds (boss-host lines, or anything already host-side)
    pass through unchanged. Anchored on the path boundary — ``/workspacefoo``
    is NOT ``/workspace`` (a naive ``startswith`` would wrongly match it).
    """
    m = re.match(r"^/workspace(/.*)?$", cwd)
    if not m:
        return cwd
    suffix = m.group(1) or ""
    return str(_host_home() / ".mc" / "workspaces" / slug) + suffix


async def _build_agent_slug_map(session: AsyncSession) -> dict[str, Any]:
    """{slug: agent_id} from the agents table — default attribution."""
    from app.models import Agent

    result = await session.exec(select(Agent))
    return {_slugify_agent_name(a.name): a.id for a in result.all()}


def _normalize_workspace_path(p: str) -> str:
    """Realpath-normalizes a cwd/workspace_path for exact-match comparison.

    Tolerates trailing slashes and relative segments. Safe on paths that
    don't exist on this filesystem (os.path.realpath never raises for a
    missing path — it just normalizes the components it can).
    """
    if not p:
        return ""
    return os.path.realpath(p.rstrip("/"))


async def _build_task_workspace_map(session: AsyncSession) -> dict[str, list[dict[str, Any]]]:
    """{normalized workspace_path: [candidate task dicts]} for attribution.

    Only tasks with a non-null workspace_path are loaded (one query per
    harvest cycle, same pattern as _build_agent_slug_map). Multiple tasks
    can share a workspace_path (re-runs reuse the same worktree dir) — all
    candidates are kept here, disambiguated later by _resolve_task_id.
    """
    from app.models.task import Task
    from app.services.git_service import slugify_workspace_slug

    result = await session.exec(
        select(Task.id, Task.title, Task.workspace_path, Task.created_at, Task.completed_at)
        .where(Task.workspace_path.is_not(None))
    )

    workspace_map: dict[str, list[dict[str, Any]]] = {}
    for task_id, title, workspace_path, created_at, completed_at in result.all():
        norm = _normalize_workspace_path(workspace_path)
        if not norm:
            continue
        workspace_map.setdefault(norm, []).append({
            "task_id": task_id,
            "branch": f"task/{slugify_workspace_slug(title)}",
            "created_at": created_at,
            "completed_at": completed_at,
        })
    return workspace_map


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _resolve_task_id(
    candidates: list[dict[str, Any]],
    git_branch: str | None,
    ts: datetime,
) -> Any | None:
    """Picks the task_id for an event given same-workspace_path candidates.

    Cascade:
    1. Exactly one candidate → that one (the common case, no collision).
    2. gitBranch == 'task/{slug}' narrows to matching candidates; if that's
       down to exactly one, use it.
    3. Among the remaining candidates, the one whose lifetime window
       (created_at .. completed_at + grace, open-ended if not completed)
       contains the event ts, newest created_at first.
    4. Otherwise: newest created_at wins.
    """
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]["task_id"]

    pool = candidates
    if git_branch:
        branch_matches = [c for c in pool if c["branch"] == git_branch]
        if len(branch_matches) == 1:
            return branch_matches[0]["task_id"]
        if branch_matches:
            pool = branch_matches

    ts_aware = _aware(ts)
    window_matches = []
    for c in pool:
        start = _aware(c["created_at"])
        end = _aware(c["completed_at"]) + _TASK_WINDOW_GRACE if c["completed_at"] else None
        if start <= ts_aware and (end is None or ts_aware <= end):
            window_matches.append(c)
    if window_matches:
        window_matches.sort(key=lambda c: c["created_at"], reverse=True)
        return window_matches[0]["task_id"]

    newest = max(pool, key=lambda c: c["created_at"])
    return newest["task_id"]


async def _load_dispatch_tasks(
    session: AsyncSession, records: list[dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    """{task id (lower-case str): {"task_id", "completed_at"}} for every
    dispatch marker in ``records`` whose task still exists — a marker for a
    deleted task must never become a dangling FK
    (``model_usage_events_task_id_fkey``)."""
    from app.models.task import Task

    wanted: set[uuid.UUID] = set()
    for rec in records:
        marker = rec.get("dispatch_task_id")
        if not marker:
            continue
        try:
            wanted.add(uuid.UUID(marker))
        except ValueError:
            continue
    if not wanted:
        return {}
    result = await session.exec(
        select(Task.id, Task.completed_at).where(Task.id.in_(wanted))
    )
    return {
        str(task_id).lower(): {"task_id": task_id, "completed_at": completed_at}
        for task_id, completed_at in result.all()
    }


def _dispatch_task_for_rec(
    rec: dict[str, Any], ts: datetime, dispatch_tasks: dict[str, dict[str, Any]]
) -> Any | None:
    """The task the transcript named before this record, if it exists and the
    record is not long after that task finished (same grace window as the
    cwd match — a session that drifts into plain chat after the task is done
    must not keep billing it)."""
    marker = rec.get("dispatch_task_id")
    if not marker:
        return None
    task = dispatch_tasks.get(marker)
    if task is None:
        return None
    completed_at = task["completed_at"]
    if completed_at is not None and _aware(ts) > _aware(completed_at) + _TASK_WINDOW_GRACE:
        return None
    return task["task_id"]


_PLACE_SKIP_FOLDERS = frozenset({".mc", "journal", "previews"})
#: No place session file above this size is read (a place can grow one forever).
_PLACE_FILE_MAX_BYTES = 256 * 1024 * 1024


def _place_jsonl_entries(
    folder_path: str, place_id: uuid.UUID, place_dir: Path,
    found: list[tuple[uuid.UUID, Path, Path]], entries: list[Any] | None = None,
) -> None:
    """Append the regular ``*.jsonl`` files directly in a session folder,
    skipping links and files over the cap. A skipped file logs the place id
    only (never a path or content)."""
    if entries is None:
        try:
            with os.scandir(folder_path) as it:
                entries = sorted(it, key=lambda entry: entry.name)
        except OSError:
            return
    for entry in entries:
        if not entry.name.endswith(".jsonl"):
            continue
        try:
            if not entry.is_file(follow_symlinks=False):
                continue
            size = entry.stat(follow_symlinks=False).st_size
        except OSError:
            continue
        if size > _PLACE_FILE_MAX_BYTES:
            logger.warning(
                "token_harvester: place %s session file exceeds %d bytes; skipped",
                place_id, _PLACE_FILE_MAX_BYTES,
            )
            continue
        found.append((place_id, place_dir, Path(entry.path)))


def _place_omp_session_files(places_root: Path) -> list[tuple[uuid.UUID, Path, Path]]:
    """The omp session files of places: ``(place id, place folder, file)`` for
    regular ``*.jsonl`` files directly in ``omp/<cwd>/`` and one level deeper
    in ``omp/<cwd>/<session>/`` (a helper's own session). Links are never
    followed; ``.mc/``, ``journal/``, ``previews/`` and ``work/`` are never
    entered (ADR-121 §7). Sorted for a stable pass."""
    found: list[tuple[uuid.UUID, Path, Path]] = []
    try:
        with os.scandir(places_root) as it:
            places = sorted(it, key=lambda entry: entry.name)
    except OSError:
        return found
    for place_entry in places:
        try:
            if not place_entry.is_dir(follow_symlinks=False):
                continue
            place_id = uuid.UUID(place_entry.name)
        except (OSError, ValueError):
            continue
        place_dir = Path(place_entry.path)
        omp_dir = place_dir / "omp"
        try:
            if not stat.S_ISDIR(os.lstat(omp_dir).st_mode):
                continue
            with os.scandir(omp_dir) as it:
                folders = sorted(it, key=lambda entry: entry.name)
        except OSError:
            continue
        for folder_entry in folders:
            try:
                if (folder_entry.name in _PLACE_SKIP_FOLDERS
                        or not folder_entry.is_dir(follow_symlinks=False)):
                    continue
                with os.scandir(folder_entry.path) as it:
                    entries = sorted(it, key=lambda entry: entry.name)
            except OSError:
                continue
            _place_jsonl_entries(folder_entry.path, place_id, place_dir, found, entries=entries)
            for entry in entries:
                if entry.name in _PLACE_SKIP_FOLDERS:
                    continue
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                _place_jsonl_entries(entry.path, place_id, place_dir, found)
    return found


async def _mark_place_file_failed(session: AsyncSession, path: Path, mtime: float) -> None:
    """Remember the ``mtime`` a file had before it failed, so an unchanged
    broken file is not read again on every pass; what is written later changes
    it. Keeps the stored line offset (0 when new)."""
    from app.utils import utcnow

    row = (await session.exec(select(ModelUsageHarvestState).where(
        ModelUsageHarvestState.file_path == str(path)))).first()
    if row is None:
        row = ModelUsageHarvestState(file_path=str(path), mtime=mtime, processed_lines=0)
    row.mtime = mtime
    row.updated_at = utcnow()
    session.add(row)
    await session.commit()


async def _load_prices_and_state(
    session: AsyncSession, all_prices: list[ModelPrice], state_map: dict[str, ModelUsageHarvestState],
) -> None:
    """Fill both in place. Needed again after every rollback: it expires the
    loaded rows, and the next file that touches one would fail as well."""
    all_prices[:] = (await session.exec(select(ModelPrice))).all()
    states = (await session.exec(select(ModelUsageHarvestState))).all()
    state_map.clear()
    state_map.update({state.file_path: state for state in states})


async def run_harvest(
    session: AsyncSession,
    *,
    agent_base_paths: list[str] | None = None,
    boss_base_paths: list[str] | None = None,
    agent_slug_map: dict[str, Any] | None = None,
    task_workspace_map: dict[str, list[dict[str, Any]]] | None = None,
    grok_log_path: str | None = None,
    grok_sessions_path: str | None = None,
    hermes_state_db_path: str | None = None,
    heads_root: str | None = None,
    places_root: str | None = None,
    boss_checkout_path: str | None = None,
    machine: bool | None = None,
) -> dict[str, int]:
    """Scans all JSONL files, parses assistant lines, and inserts events.

    Configurable via:
    - agent_base_paths: paths to ~/.mc/agents-like directories
                        (default: settings.token_harvest_paths, expanduser)
    - boss_base_paths: paths to ~/.claude/projects-like directories
    - boss_checkout_path: the lead's working dir (default lead_checkout_path());
      only <base>/<encode_cwd(it)>/** is booked on the lead, every other
      MC-looking transcript under a boss base goes to the operator bucket
    - agent_slug_map: {slug: agent_id} for agent lookup (optional)
    - task_workspace_map: {normalized workspace_path: [candidate task dicts]}
                          for task attribution (optional, built from DB if
                          omitted — see _build_task_workspace_map)
    - grok_log_path / grok_sessions_path: Grok Build CLI sources (default:
      settings.grok_harvest_path / settings.grok_sessions_path, expanduser)
    - hermes_state_db_path: Hermes sqlite ledger (default:
      settings.hermes_state_db_path, expanduser)
    - heads_root: head run folders (default: settings.heads_root)
    - places_root: places folder (default: places.place_root()), whose
      ``omp/<cwd>/*.jsonl`` sessions are Argyelan's own chats
    - machine: read the sources outside Argyelan (boss_base_paths, Grok,
      Hermes)? Default: the saved usage-scope switch, off on a fresh install.

    Returns:
        {"files_scanned": N, "new_events": M, "raised_events": U,
         "operator_session_events": O, "backfilled_task_id": L, "reattributed_task_id": R,
         "grok_skipped_no_summary": G,
         "hermes_sessions_scanned": H, "source_errors": E}
    """
    from app.config import settings as app_settings

    # Default paths from settings (expanduser)
    if agent_base_paths is None:
        harvest_paths = getattr(app_settings, "token_harvest_paths", [
            "~/.mc/agents",
        ])
        agent_base_paths = [_expand_harvest_path(p) for p in harvest_paths]

    outside = outside_source_paths()
    if boss_base_paths is None:
        boss_base_paths = outside["claude"]
    if grok_log_path is None:
        grok_log_path = outside["grok"]
    if grok_sessions_path is None:
        grok_sessions_path = outside["grok_sessions"]
    if hermes_state_db_path is None:
        hermes_state_db_path = outside["hermes"]
    if machine is None:
        machine = await usage_scope.machine_enabled(session)

    if heads_root is None:
        heads_root = str(getattr(app_settings, "heads_root", _host_home() / ".mc" / "heads"))
    if places_root is None:
        from app.services.places import place_root

        places_root = str(place_root())
    from app.models.chat_record import Chat

    place_agents = {
        place_id: legacy_agent_id
        for place_id, legacy_agent_id in (await session.exec(
            select(Chat.place_id, Chat.legacy_agent_id).where(Chat.place_id.is_not(None))
        )).all()
    }

    if agent_slug_map is None:
        # Default: attribution from the agents table (slug = name-based)
        agent_slug_map = await _build_agent_slug_map(session)

    if task_workspace_map is None:
        task_workspace_map = await _build_task_workspace_map(session)

    # Boss agent for ~/.claude attribution (host agent, slug starts with "boss")
    boss_agent_id = next(iter(lead_agent_ids(agent_slug_map)), None)
    grok_agent_id = agent_slug_map.get("grok")
    hermes_agent_id = agent_slug_map.get("hermes")

    # Load prices once (for cost calculation)
    # and the harvest state (all known files)
    all_prices: list[ModelPrice] = []
    state_map: dict[str, ModelUsageHarvestState] = {}
    await _load_prices_and_state(session, all_prices, state_map)

    stats = {
        "files_scanned": 0,
        "new_events": 0,
        "raised_events": 0,
        "operator_session_events": 0,
        "backfilled_task_id": 0,
        "reattributed_task_id": 0,
        "grok_skipped_no_summary": 0,
        "hermes_sessions_scanned": 0,
        "source_errors": 0,
    }

    # Per-source isolation (review fix, 21.07.): each of the three sources
    # below runs in its own try/except AND commits its own work immediately
    # afterward. Without the per-source commit, one source raising midway
    # could leave the AsyncSession needing a rollback that would also discard
    # the OTHER sources' already-processed-but-uncommitted events — a single
    # final commit made every source's success depend on every other source
    # not blowing up.

    # ── Claude Code + omp scan: ~/.mc/agents/{slug}/claude-config/projects/**/*.jsonl
    #    AND ~/.mc/agents/{slug}/omp-sessions/**/*.jsonl (ADR-045 omp harness,
    #    e.g. Sparky) — Argyelan's own ─────────────────────────────────────
    # Lazy: claude_chat_runner imports this module.
    from app.services.claude_chat_runner import CHATS_DIRNAME

    # Which passes finished (usage_reads: the overview's measured_at/stale).
    # The chats are read from the agent folders, the head runs and the places'
    # own omp folders; none of them there is no reading.
    chats_read = (
        any(Path(b).exists() for b in agent_base_paths)
        or Path(heads_root).is_dir()
        or Path(places_root).is_dir()
    )
    outside_read = True
    try:
        for base_str in agent_base_paths:
            base = Path(base_str)
            if not base.exists():
                continue
            for pattern in (
                "*/claude-config/projects/**/*.jsonl",
                # Further chats: own CLAUDE_CONFIG_DIR per chat, own projects/
                # (start-claude.sh --chat links skills/plugins/... but never
                # projects/). A line reachable via two paths still lands once:
                # the line uuid is the dedup key (message_uuid UNIQUE).
                f"*/claude-config/{CHATS_DIRNAME}/*/projects/**/*.jsonl",
                "*/omp-sessions/**/*.jsonl",
            ):
                for jsonl_path in sorted(base.glob(pattern)):
                    # Slug from the path segment directly under base
                    try:
                        rel = jsonl_path.relative_to(base)
                        slug = rel.parts[0]
                    except (ValueError, IndexError):
                        slug = "unknown"

                    agent_id = agent_slug_map.get(slug)
                    harness = _harness_from_slug(slug)

                    await _process_jsonl_file(
                        session=session,
                        path=str(jsonl_path),
                        agent_id=agent_id,
                        harness=harness,
                        outside=False,
                        all_prices=all_prices,
                        state_map=state_map,
                        stats=stats,
                        task_workspace_map=task_workspace_map,
                        cwd_translate_slug=slug,
                    )
        await session.commit()
    except Exception as e:
        logger.error("run_harvest: claude/omp source failed: %s", e)
        await session.rollback()
        stats["source_errors"] += 1
        chats_read = False

    # ── Host Claude Code: ~/.claude/projects/**/*.jsonl — outside Argyelan,
    #    only while the switch is on. Errors are logged by type only: their
    #    text may carry a path. ─────────────────────────────────────────────
    try:
        lead_dir_name = lead_project_dir_name(boss_checkout_path)
        for base_str in boss_base_paths if machine else []:
            base = Path(base_str)
            if not base.exists():
                continue
            lead_dir = base / lead_dir_name
            _warn_if_lead_dir_missing(base, lead_dir)
            for jsonl_path in sorted(base.glob("**/*.jsonl")):
                # The lead's own sessions (and their subagents) live in exactly
                # one project dir. Anything else under ~/.claude/projects is the
                # operator's own Claude Code — never the lead, whatever its cwd.
                is_lead = _is_under(jsonl_path, lead_dir)
                await _process_jsonl_file(
                    session=session,
                    path=str(jsonl_path),
                    agent_id=boss_agent_id if is_lead else None,
                    harness=HOST_CLI_HARNESS if is_lead else OPERATOR_SESSION_HARNESS,
                    outside=True,
                    all_prices=all_prices,
                    state_map=state_map,
                    stats=stats,
                    task_workspace_map=task_workspace_map,
                )
        await session.commit()
    except Exception as e:
        logger.error("run_harvest: host claude source failed: %s", type(e).__name__)
        await session.rollback()
        stats["source_errors"] += 1
        outside_read = False

    # ── Grok source: ~/.grok/logs/unified.jsonl — outside Argyelan ─────────
    try:
        if machine and Path(grok_log_path).exists():
            await _process_grok_file(
                session=session,
                path=grok_log_path,
                sessions_base=grok_sessions_path,
                agent_id=grok_agent_id,
                all_prices=all_prices,
                state_map=state_map,
                stats=stats,
                task_workspace_map=task_workspace_map,
            )
        await session.commit()
    except Exception as e:
        logger.error("run_harvest: grok source failed: %s", type(e).__name__)
        await session.rollback()
        stats["source_errors"] += 1
        outside_read = False

    # ── Hermes source: ~/.hermes/state.db (sqlite) — outside Argyelan ───────
    try:
        if machine and Path(hermes_state_db_path).exists():
            if not await _harvest_hermes(
                session=session,
                state_db_path=hermes_state_db_path,
                agent_id=hermes_agent_id,
                all_prices=all_prices,
                stats=stats,
                state_map=state_map,
                task_workspace_map=task_workspace_map,
            ):
                stats["source_errors"] += 1
                outside_read = False
        await session.commit()
    except Exception as e:
        logger.error("run_harvest: hermes source failed: %s", type(e).__name__)
        await session.rollback()
        stats["source_errors"] += 1
        outside_read = False

    # ── Head runs: <heads_root>/<run_id>/{omp-sessions,claude-config} ──────
    try:
        if Path(heads_root).is_dir():
            await _harvest_heads(
                session=session,
                heads_root=Path(heads_root),
                all_prices=all_prices,
                state_map=state_map,
                stats=stats,
            )
        await session.commit()
    except Exception as e:
        logger.error("run_harvest: heads source failed: %s", e)
        await session.rollback()
        stats["source_errors"] += 1
        chats_read = False

    # ── Chats with a place of their own: places/<id>/omp/<cwd>[/<session>]/*.jsonl ──
    try:
        place_files = _place_omp_session_files(Path(places_root))
    except Exception as e:
        logger.error("run_harvest: places source failed: %s", type(e).__name__)
        await session.rollback()
        stats["source_errors"] += 1
        chats_read = False
        place_files = []
    for place_id, place_dir, jsonl_path in place_files:
        try:
            before = os.lstat(jsonl_path).st_mtime
        except OSError:
            continue
        try:
            await _process_jsonl_file(
                session=session,
                path=str(jsonl_path),
                agent_id=place_agents.get(place_id),
                harness="omp",
                outside=False,
                all_prices=all_prices,
                state_map=state_map,
                stats=stats,
                task_workspace_map=task_workspace_map,
                root=place_dir,
            )
            await session.commit()
        except Exception as e:
            stats["source_errors"] += 1
            logger.error("run_harvest: place file failed: %s", type(e).__name__)
            try:
                await session.rollback()
                # A database that was away says nothing about the file: it is
                # read again the next time. An OSError that names a file is
                # about that file and is marked like any other file failure.
                if not isinstance(e, SQLAlchemyError) and not (
                    isinstance(e, OSError) and e.filename is None
                ):
                    await _mark_place_file_failed(session, jsonl_path, before)
                await _load_prices_and_state(session, all_prices, state_map)
            except Exception as again:  # noqa: BLE001 — the database is still away: the next pass goes on
                logger.error("run_harvest: places stopped: %s", type(again).__name__)
                await session.rollback()
                chats_read = False
                break

    # A pass that found nothing new still counts as an answer. The outside
    # sources answer only while the switch is on and one of them can be read
    # at all (on a fresh install nothing is mounted: that is no answer).
    outside_readable = (
        any(Path(b).exists() for b in boss_base_paths)
        or Path(grok_log_path).exists()
        or Path(hermes_state_db_path).exists()
    )
    # The box of every row booked since the last placement, from the runtimes
    # of now (usage_scope.place_boxes) — bench rows written in between too.
    try:
        from app.models.usage_read import UsageRead

        placing_at = datetime.now(timezone.utc)
        last = await session.get(UsageRead, "placed")
        since = last.measured_at if last is not None and last.measured_at else placing_at - timedelta(days=1)
        await usage_scope.place_boxes(session, since)
        await usage_scope.mark_read(session, "placed", placing_at)
    except Exception as e:  # noqa: BLE001 — never fail the harvest over the box column
        logger.warning("run_harvest: boxes not placed: %s", type(e).__name__)
        await session.rollback()

    # The split by kind of the rows booked before it was stored, a piece per pass.
    try:
        from app.services.usage_cost_parts import fill_cost_parts

        await fill_cost_parts(session)
    except Exception as e:  # noqa: BLE001 — never fail the harvest over the split
        logger.warning("run_harvest: cost split not filled: %s", type(e).__name__)
        await session.rollback()

    try:
        read_at = datetime.now(timezone.utc)
        if chats_read:
            await usage_scope.mark_read(session, "chats", read_at)
        if machine and outside_read and outside_readable:
            await usage_scope.mark_read(session, "terminal", read_at)
    except Exception as e:  # noqa: BLE001 — never fail the harvest over a timestamp
        logger.warning("run_harvest: reading time not saved: %s", type(e).__name__)
        await session.rollback()

    logger.info(
        "run_harvest: files=%d new=%d raised=%d backfilled_task_id=%d "
        "reattributed_task_id=%d grok_skipped_no_summary=%d "
        "hermes_sessions_scanned=%d source_errors=%d",
        stats["files_scanned"],
        stats["new_events"],
        stats["raised_events"],
        stats["backfilled_task_id"],
        stats["reattributed_task_id"],
        stats["grok_skipped_no_summary"],
        stats["hermes_sessions_scanned"],
        stats["source_errors"],
    )
    return stats


async def _process_jsonl_file(
    session: AsyncSession,
    path: str,
    agent_id: Any | None,
    harness: str,
    outside: bool,
    all_prices: list[ModelPrice],
    state_map: dict[str, ModelUsageHarvestState],
    stats: dict[str, int],
    task_workspace_map: dict[str, list[dict[str, Any]]] | None = None,
    cwd_translate_slug: str | None = None,
    head: dict[str, Any] | None = None,
    root: Path | None = None,
) -> None:
    """Processes a single JSONL file (offset resume, batch insert).

    cwd_translate_slug: agent slug for container→host cwd rewrite (agent
    paths only — host ~/.claude lines already carry a host-native cwd and
    never get translated).
    outside: a file outside Argyelan (host ~/.claude): every line counts,
    booked as origin "terminal"; the path and session id are stored only as
    keyed hashes (usage_scope), in the rows and in the harvest state.
    head: attribution of a head run ({task_id, head_run_id, locality}) —
    taken as given; no cwd matching, no backfill.
    root: a place's own folder: the file is read below it without following
    links (``open_below``).
    """
    stats["files_scanned"] += 1

    try:
        if root is not None:
            st = os.lstat(path)
            if not stat.S_ISREG(st.st_mode):
                return
            if st.st_size > _PLACE_FILE_MAX_BYTES:
                logger.warning(
                    "token_harvester: place %s session file exceeds %d bytes; skipped",
                    root.name, _PLACE_FILE_MAX_BYTES,
                )
                return
            current_mtime = st.st_mtime
        else:
            current_mtime = os.path.getmtime(path)
    except OSError:
        return

    key = usage_scope.file_key(path) if outside else path
    state = await _harvest_state(session, state_map, key, legacy=path)
    # mtime skip: file unchanged → skip
    if state and state.mtime == current_mtime:
        return  # nothing new in this file

    processed_lines = state.processed_lines if state else 0

    # Counted BEFORE reading: a line written in between is read again next time
    # (harmless, answers are keyed). Counted after, it would never be booked.
    total_lines = _count_lines(path, root=root) if root is not None else _count_lines(path)

    # Read lines (from offset)
    stopped: list[int] = []
    records = (
        harvest_file(path, processed_lines, root=root, stopped=stopped)
        if root is not None
        else harvest_file(path, processed_lines, stopped=stopped)
    )
    if cwd_translate_slug:
        for rec in records:
            rec["cwd"] = _translate_agent_cwd(rec.get("cwd", ""), cwd_translate_slug)
    if not records:
        if stopped:
            await _note_failed_read(session, state_map, key, stopped[0])
        else:
            # File changed but no new valid lines → update state
            await _update_harvest_state(session, state_map, key, current_mtime, total_lines)
        return

    # An omp line's key is "<file stem>:<id>": outside Argyelan it would name
    # the session, so it is hashed. Rows booked under the plain key still
    # count as booked (legacy → hashed below), nothing is booked twice.
    legacy_of: dict[str, str] = {}
    if outside:
        for rec in records:
            if rec.get("harness") == "omp":
                hashed = usage_scope.line_key(rec["uuid"])
                legacy_of[hashed] = rec["uuid"]
                rec["uuid"] = hashed
    hashed_of = {legacy: hashed for hashed, legacy in legacy_of.items()}

    # Batch dedup: which uuids are already in the DB, and which of those
    # still have task_id IS NULL (candidates for the backfill pass below)?
    booked_lines = {
        hashed_of.get(row.message_uuid, row.message_uuid): row
        for row in await _booked_rows(
            session,
            ModelUsageEvent.message_uuid,
            [r["uuid"] for r in records] + list(hashed_of),
        )
    }
    # uuid → event.id, only for rows still missing task_id
    existing_untasked: dict[str, Any] = {
        u: row.id for u, row in booked_lines.items() if row.task_id is None
    }
    # uuid → (event.id, task_id) for rows that already have a task — the
    # dispatch marker may correct them (see the re-attribution pass below)
    existing_tasked: dict[str, tuple[Any, Any]] = {
        u: (row.id, row.task_id) for u, row in booked_lines.items() if row.task_id is not None
    }

    task_workspace_map = task_workspace_map or {}
    dispatch_tasks = (
        await _load_dispatch_tasks(session, records) if head is None else {}
    )

    def _resolve_task_for_rec(rec: dict[str, Any], ts: datetime) -> Any | None:
        if head is not None:
            return head["task_id"]
        dispatched = _dispatch_task_for_rec(rec, ts, dispatch_tasks)
        if dispatched is not None:
            return dispatched
        norm_cwd = _normalize_workspace_path(rec.get("cwd", ""))
        candidates = task_workspace_map.get(norm_cwd)
        if not candidates:
            return None
        return _resolve_task_id(candidates, rec.get("git_branch"), ts)

    def _new_event(rec: dict[str, Any]) -> ModelUsageEvent:
        ts = _parse_ts(rec["timestamp"])
        model = rec["model"]
        return ModelUsageEvent(
            id=uuid.uuid4(),
            agent_id=agent_id,
            task_id=_resolve_task_for_rec(rec, ts),
            harness=harness,
            model=model,
            # Top-level `provider` (omp lines only) wins over the heuristic — it
            # comes straight from the API response and avoids the heuristic
            # misclassifying "Organization/model" style Qwen models as lmstudio.
            provider=rec.get("provider") or _provider_from_model(model),
            session_id=(
                usage_scope.session_key(rec["session_id"]) if outside else rec["session_id"]
            ),
            message_uuid=rec["uuid"],
            message_id=rec.get("message_key"),
            input_tokens=rec["input_tokens"],
            output_tokens=rec["output_tokens"],
            cache_read_tokens=rec["cache_read_tokens"],
            cache_write_tokens=rec["cache_write_tokens"],
            cache_write_1h_tokens=rec.get("cache_write_1h_tokens"),
            **_cost_of_record(rec, ts, all_prices),
            ts=ts,
            source_file=key,
            origin=usage_scope.ORIGIN_TERMINAL if outside else usage_scope.ORIGIN_CHAT,
            head_run_id=head["head_run_id"] if head else None,
            locality=head["locality"] if head else None,
        )

    new_events_count = await _book_answers(
        session, records, booked_lines, _new_event, stats, legacy_of=legacy_of
    )
    stats["new_events"] += new_events_count
    if harness == OPERATOR_SESSION_HARNESS:
        stats["operator_session_events"] += new_events_count

    # Backfill pass: lines already harvested (dedup-skipped above) whose
    # event still has task_id IS NULL get re-attributed now that the task
    # workspace map may know about them (e.g. re-harvest after a task's
    # workspace_path was set). Orphaned events whose JSONL no longer exists
    # are simply never visited here and stay NULL — never guessed.
    if existing_untasked:
        for rec in records:
            event_id = existing_untasked.get(rec["uuid"])
            if event_id is None:
                continue
            ts = _parse_ts(rec["timestamp"])
            task_id = _resolve_task_for_rec(rec, ts)
            if task_id is None:
                continue
            await session.exec(
                update(ModelUsageEvent)
                .where(ModelUsageEvent.id == event_id)
                .values(task_id=task_id)
            )
            stats["backfilled_task_id"] += 1

    # Re-attribution pass: rows harvested before the dispatch marker was read
    # may sit on the wrong task — the old cwd match picks the newest task in
    # a shared folder (live 19.10.: 14 rows of one session on a neighbouring
    # bench task). Only the marker overrides a stored task_id, and only when
    # it resolves (task exists, turn inside its window); the cwd match never
    # moves a row that already has a task.
    if existing_tasked:
        for rec in records:
            row = existing_tasked.get(rec["uuid"])
            if row is None:
                continue
            event_id, stored_task_id = row
            ts = _parse_ts(rec["timestamp"])
            dispatched = _dispatch_task_for_rec(rec, ts, dispatch_tasks)
            if dispatched is None or dispatched == stored_task_id:
                continue
            await session.exec(
                update(ModelUsageEvent)
                .where(ModelUsageEvent.id == event_id)
                .values(task_id=dispatched)
            )
            stats["reattributed_task_id"] += 1

    # Update harvest state
    if stopped:
        await _note_failed_read(session, state_map, key, stopped[0])
    else:
        await _update_harvest_state(session, state_map, key, current_mtime, total_lines)


_LOOKUP_CHUNK = 5_000  # a statement takes at most 32,767 parameters (asyncpg)


async def _booked_rows(session: AsyncSession, column: Any, values: list[str]) -> list[Any]:
    """The booked rows whose ``column`` (message_uuid or message_id) is one of
    ``values``, as plain rows: another run may change them meanwhile."""
    rows: list[Any] = []
    for i in range(0, len(values), _LOOKUP_CHUNK):
        rows += (
            await session.exec(
                select(
                    ModelUsageEvent.id,
                    ModelUsageEvent.message_uuid,
                    ModelUsageEvent.message_id,
                    ModelUsageEvent.task_id,
                    ModelUsageEvent.output_tokens,
                    ModelUsageEvent.ts,
                ).where(column.in_(values[i : i + _LOOKUP_CHUNK]))
            )
        ).all()
    return rows


async def _removed_uuids(session: AsyncSession, uuids: list[str]) -> set[str]:
    """The uuids among ``uuids`` that the count-once cleanup removed."""
    found: set[str] = set()
    for i in range(0, len(uuids), _LOOKUP_CHUNK):
        found.update(
            (
                await session.exec(
                    select(ModelUsageRemoved.message_uuid).where(
                        ModelUsageRemoved.message_uuid.in_(uuids[i : i + _LOOKUP_CHUNK])
                    )
                )
            ).all()
        )
    return found


def _cost_of_record(
    rec: dict[str, Any], ts: datetime, all_prices: list[ModelPrice]
) -> dict[str, float | None]:
    """List-price cost of one parsed record and its split (None: no price for
    the model)."""
    tokens = (rec["input_tokens"], rec["cache_read_tokens"], rec["cache_write_tokens"])
    return cost_columns(
        match_price(rec["model"], ts, all_prices, request_tokens(rec["harness"], *tokens)),
        rec["input_tokens"],
        rec["output_tokens"],
        rec["cache_read_tokens"],
        rec["cache_write_tokens"],
        rec.get("cache_write_1h_tokens"),
    )


async def _raise_row(session: AsyncSession, row_id: Any, line: ModelUsageEvent) -> bool:
    """Puts the numbers of ``line`` on a booked row if ``line`` is the better
    line of the answer: higher output, or the same output and later. The
    condition is part of the UPDATE, so of two runs at once the better line
    stays, whichever comes last. True when the row changed."""
    result = await session.exec(
        update(ModelUsageEvent)
        .where(
            ModelUsageEvent.id == row_id,
            or_(
                ModelUsageEvent.output_tokens < line.output_tokens,
                and_(
                    ModelUsageEvent.output_tokens == line.output_tokens,
                    ModelUsageEvent.ts < line.ts,
                ),
            ),
        )
        .values(
            input_tokens=line.input_tokens,
            output_tokens=line.output_tokens,
            cache_read_tokens=line.cache_read_tokens,
            cache_write_tokens=line.cache_write_tokens,
            cache_write_1h_tokens=line.cache_write_1h_tokens,
            **{name: getattr(line, name) for name in COST_COLUMNS},
            ts=line.ts,
        )
        .execution_options(synchronize_session=False)
    )
    return bool(result.rowcount)


async def _book_answers(
    session: AsyncSession,
    records: list[dict[str, Any]],
    booked_lines: dict[str, Any],
    new_event: Callable[[dict[str, Any]], ModelUsageEvent],
    stats: dict[str, int],
    legacy_of: dict[str, str] | None = None,
) -> int:
    """Books the records of one file, one row per answer; returns the new rows.

    The lines of one answer share a ``message_key``. The line with the highest
    output wins, on a tie the last one, and all numbers come from that line.
    A row that already stands for the answer is raised to it, never doubled:

    1. the row that carries the key (an earlier run, another file);
    2. a row from before the key existed, booked on one of these lines: it
       gets the key;
    3. a line the count-once cleanup removed: the answer is already counted
       in the row that stayed, nothing is booked.

    Lines without a key (no message.id, omp) are booked per uuid.
    ``legacy_of`` (hashed uuid → plain uuid, omp lines outside Argyelan): a
    line the cleanup removed under its plain key stays removed.
    """
    answers: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        answers.setdefault(rec.get("message_key") or f"uuid:{rec['uuid']}", []).append(rec)

    booked = {
        row.message_id: row
        for row in await _booked_rows(
            session,
            ModelUsageEvent.message_id,
            [key for key, lines in answers.items() if lines[0].get("message_key")],
        )
    }
    unknown = [
        rec["uuid"]
        for key, lines in answers.items()
        if key not in booked
        for rec in lines
        if rec["uuid"] not in booked_lines
    ]
    legacy_of = legacy_of or {}
    removed = await _removed_uuids(session, unknown + [legacy_of[u] for u in unknown if u in legacy_of])
    removed |= {u for u in unknown if legacy_of.get(u) in removed}

    new_rows = 0
    for lines in answers.values():
        _, best = max(
            enumerate(lines), key=lambda il: (il[1]["output_tokens"], _parse_ts(il[1]["timestamp"]), il[0])
        )
        key = best.get("message_key")
        row = booked.get(key) if key else None
        if row is None:
            known = [booked_lines[rec["uuid"]] for rec in lines if rec["uuid"] in booked_lines]
            if known and key is None:
                continue
            if known:
                row = max(known, key=lambda r: (r.output_tokens, _aware(r.ts)))
                if row.message_id is None:
                    await session.exec(
                        update(ModelUsageEvent)
                        .where(ModelUsageEvent.id == row.id)
                        .values(message_id=key)
                        .execution_options(synchronize_session=False)
                    )
        if row is None:
            if any(rec["uuid"] in removed for rec in lines):
                continue
            event = new_event(best)
            # Idempotent insert: the UNIQUE keys as backstop (race condition
            # when two harvester runs execute in parallel). A nested
            # transaction (SAVEPOINT) so an IntegrityError only rolls back
            # this one row instead of losing the whole batch.
            try:
                async with session.begin_nested():
                    session.add(event)
                new_rows += 1
                continue
            except IntegrityError:
                logger.debug("harvest: %s booked by a parallel run", key or best["uuid"])
                if key is None:
                    continue
                parallel = await _booked_rows(session, ModelUsageEvent.message_id, [key])
                if not parallel:
                    continue
                row = parallel[0]
        if (row.output_tokens, _aware(row.ts)) < (
            best["output_tokens"],
            _parse_ts(best["timestamp"]),
        ) and await _raise_row(session, row.id, new_event(best)):
            stats["raised_events"] += 1
    return new_rows


_RUN_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_HEAD_TRANSCRIPT_GLOBS = {
    # mc-head passes --session-dir <run>/omp-sessions (scripts/head/mc-head)
    "omp": "omp-sessions/**/*.jsonl",
    # mc-head sets CLAUDE_CONFIG_DIR=<run>/claude-config; subagents included
    "claude": "claude-config/projects/**/*.jsonl",
}


def _read_head_spec(run_dir: Path) -> dict[str, Any] | None:
    """spec.json of a head run, or None when it is missing or unreadable."""
    try:
        spec = json.loads((run_dir / "spec.json").read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(spec, dict) or spec.get("run_id") != run_dir.name:
        return None
    return spec


async def _harvest_heads(
    session: AsyncSession,
    heads_root: Path,
    all_prices: list[ModelPrice],
    state_map: dict[str, ModelUsageHarvestState],
    stats: dict[str, int],
) -> None:
    """Head runs (docs/specs/head-launcher.md) — one folder per run.

    Attribution comes from spec.json, written by the backend before the
    head starts: task_id (only if the task still exists — never a dangling
    FK), head_run_id = the folder name, harness ``head-<harness>``, locality
    from ``spec.locality`` or, for runs started before that field existed,
    from the runtime row (same rule as the pair table). No agent: heads are
    not persistent agents. Only the two transcript folders mc-head gives a
    head are read — they sit under ``<heads_root>``, which no other source
    scans, and message_uuid stays the dedup backstop.
    """
    from app.models.runtime import Runtime
    from app.models.task import Task
    from app.services.heads.pairs import is_local

    runs: list[tuple[Path, dict[str, Any]]] = []
    for run_dir in sorted(heads_root.iterdir()):
        if not _RUN_ID_RE.match(run_dir.name) or not run_dir.is_dir():
            continue
        spec = _read_head_spec(run_dir)
        if spec is None or spec.get("harness") not in _HEAD_TRANSCRIPT_GLOBS:
            continue
        runs.append((run_dir, spec))
    if not runs:
        return

    task_ids: set[uuid.UUID] = set()
    for _, spec in runs:
        try:
            task_ids.add(uuid.UUID(str(spec.get("task_id"))))
        except ValueError:
            pass
    existing_tasks: set[uuid.UUID] = set()
    if task_ids:
        result = await session.exec(select(Task.id).where(Task.id.in_(task_ids)))
        existing_tasks = set(result.all())

    runtime_locality: dict[str, str] = {}
    slugs = {s.get("runtime_slug") for _, s in runs if s.get("locality") not in ("local", "cloud")}
    slugs.discard(None)
    if slugs:
        result = await session.exec(select(Runtime).where(Runtime.slug.in_(slugs)))
        runtime_locality = {rt.slug: ("local" if is_local(rt) else "cloud") for rt in result.all()}

    for run_dir, spec in runs:
        try:
            task_id = uuid.UUID(str(spec.get("task_id")))
        except ValueError:
            task_id = None
        locality = spec.get("locality")
        if locality not in ("local", "cloud"):
            locality = runtime_locality.get(spec.get("runtime_slug"))
        head = {
            "task_id": task_id if task_id in existing_tasks else None,
            "head_run_id": run_dir.name,
            "locality": locality,
        }
        harness = f"head-{spec['harness']}"
        for jsonl_path in sorted(run_dir.glob(_HEAD_TRANSCRIPT_GLOBS[spec["harness"]])):
            await _process_jsonl_file(
                session=session,
                path=str(jsonl_path),
                agent_id=None,
                harness=harness,
                outside=False,
                all_prices=all_prices,
                state_map=state_map,
                stats=stats,
                head=head,
            )


async def _harvest_state(
    session: AsyncSession,
    state_map: dict[str, ModelUsageHarvestState],
    key: str,
    *,
    legacy: str,
) -> ModelUsageHarvestState | None:
    """The state of one source, under ``key``. A source outside Argyelan used
    to be keyed by its plain path (``legacy``): that row is moved to ``key``
    with its offset and mtime, so reading continues where it stopped — the
    past is never re-read by accident — and the path leaves the table."""
    state = state_map.get(key)
    if key == legacy:
        return state
    old = state_map.pop(legacy, None)
    if state is not None:  # both rows exist: the hashed one goes on, the path goes
        if old is not None and sa_inspect(old).persistent:
            await session.delete(old)
        return state
    if old is None:
        return None
    state = ModelUsageHarvestState(
        file_path=key, mtime=old.mtime, processed_lines=old.processed_lines,
        updated_at=old.updated_at,
    )
    if sa_inspect(old).persistent:
        await session.delete(old)
    session.add(state)
    state_map[key] = state
    return state


async def _update_harvest_state(
    session: AsyncSession,
    state_map: dict[str, ModelUsageHarvestState],
    path: str,
    mtime: float,
    total_lines: int,
) -> None:
    """Updates the harvest state for a file (upsert)."""
    from app.utils import utcnow

    state = state_map.get(path)
    if state is None:
        state = ModelUsageHarvestState(
            file_path=path,
            mtime=mtime,
            processed_lines=total_lines,
            updated_at=utcnow(),
        )
        session.add(state)
        state_map[path] = state
    else:
        state.mtime = mtime
        state.processed_lines = total_lines
        state.updated_at = utcnow()
        session.add(state)


async def _note_failed_read(
    session: AsyncSession,
    state_map: dict[str, ModelUsageHarvestState],
    path: str,
    processed_lines: int,
) -> None:
    """Keeps the first unread line and leaves mtime untouched, so the next pass
    goes on from there."""
    from app.utils import utcnow

    state = state_map.get(path)
    if state is None:
        state = ModelUsageHarvestState(
            file_path=path,
            mtime=0.0,
            processed_lines=processed_lines,
            updated_at=utcnow(),
        )
        session.add(state)
        state_map[path] = state
    else:
        state.processed_lines = max(state.processed_lines or 0, processed_lines)
        state.updated_at = utcnow()
        session.add(state)


def _count_lines(path: str, *, root: Path | None = None) -> int:
    """Counts the finished lines of a file (for offset state). A last line
    without a line break may still be in the middle of being written: it is
    left for the next read. ``root``: a place folder, opened with
    ``open_below`` (no link followed)."""
    try:
        if root is not None:
            f = _open_place_text(root, path)
            if f is None:
                return 0
        else:
            f = open(path, "r", encoding="utf-8", errors="replace")
        with f:
            return sum(1 for line in f if line.endswith("\n"))
    except OSError:
        return 0


async def backfill_omp_token_deltas(
    session: AsyncSession,
    *,
    agent_base_paths: list[str] | None = None,
    places_root: str | None = None,
    heads_root: str | None = None,
    all_prices: list[ModelPrice] | None = None,
    commit: bool = True,
) -> dict[str, int]:
    """Correction pass for omp events booked with the wrong split.

    Covers both omp kinds:
    - old omp rows booked with FULL-CONTEXT ``usage.input`` (pre
      split_omp_context), re-derived as before;
    - today's omp rows whose self-reported fresh/cacheRead split was lost to
      that derivation, repaired to what the line says.
    Rows already matching the source are left untouched (idempotent). The
    source files are all omp ones the harvester reads: agent
    ``*/omp-sessions/**/*.jsonl``, place ``omp/<cwd>/**/*.jsonl`` and head-run
    ``omp-sessions/**/*.jsonl``. Claude/Grok/Hermes events are never rewritten.
    """
    from app.config import settings as app_settings

    if agent_base_paths is None:
        harvest_paths = getattr(app_settings, "token_harvest_paths", ["~/.mc/agents"])
        agent_base_paths = [_expand_harvest_path(p) for p in harvest_paths]
    if places_root is None:
        from app.services.places import place_root

        places_root = str(place_root())
    if heads_root is None:
        heads_root = str(getattr(app_settings, "heads_root", _host_home() / ".mc" / "heads"))
    if all_prices is None:
        prices_result = await session.exec(select(ModelPrice))
        all_prices = list(prices_result.all())

    files: list[tuple[Path, Path | None]] = []
    for base_str in agent_base_paths:
        base = Path(base_str)
        if not base.exists():
            continue
        files.extend((p, None) for p in sorted(base.glob("*/omp-sessions/**/*.jsonl")))
    try:
        files.extend((path, place_dir) for _, place_dir, path in _place_omp_session_files(Path(places_root)))
    except Exception:  # noqa: BLE001 — a missing/hostile places root is no source
        pass
    heads = Path(heads_root)
    if heads.is_dir():
        for run_dir in sorted(heads.iterdir()):
            if not _RUN_ID_RE.match(run_dir.name) or not run_dir.is_dir():
                continue
            spec = _read_head_spec(run_dir)
            if spec is None or spec.get("harness") != "omp":
                continue
            files.extend((p, None) for p in sorted(run_dir.glob(_HEAD_TRANSCRIPT_GLOBS["omp"])))

    stats = {"files_scanned": 0, "events_matched": 0, "events_corrected": 0}
    for jsonl_path, root in files:
        stats["files_scanned"] += 1
        # An answer can stand twice with other numbers. Which line was booked
        # depends on whether both were there at one reading, so the row says
        # it: the line with its output and its time.
        answers: dict[str, list[dict[str, Any]]] = {}
        for rec in harvest_file(str(jsonl_path), 0, root=root):
            if rec["harness"] == "omp":
                answers.setdefault(rec["uuid"], []).append(rec)
        for answer, lines in answers.items():
            row_result = await session.exec(
                select(
                    ModelUsageEvent.id,
                    ModelUsageEvent.input_tokens,
                    ModelUsageEvent.cache_read_tokens,
                    ModelUsageEvent.output_tokens,
                    ModelUsageEvent.cache_write_tokens,
                    ModelUsageEvent.cache_write_1h_tokens,
                    ModelUsageEvent.model,
                    ModelUsageEvent.ts,
                ).where(
                    ModelUsageEvent.message_uuid == answer,
                    # Only what was booked from this very file, never a row of
                    # another program whose id a file happens to name.
                    ModelUsageEvent.source_file == str(jsonl_path),
                )
            )
            row = row_result.first()
            if row is None:
                continue
            event_id, cur_in, cur_cache, out, cache_w, cache_w_1h, model, ts = row
            booked = lines if len(lines) == 1 else [
                r for r in lines if r["output_tokens"] == out and _parse_ts(r["timestamp"]) == _aware(ts)]
            if not booked:
                continue  # none of the lines is the one booked: leave it alone
            rec = booked[-1]
            stats["events_matched"] += 1
            if cur_in == rec["input_tokens"] and cur_cache == rec["cache_read_tokens"]:
                continue  # already correct → idempotent no-op
            read = request_tokens(rec["harness"], rec["input_tokens"], rec["cache_read_tokens"], cache_w)
            cost = cost_columns(
                match_price(model, ts, all_prices, read),
                rec["input_tokens"],
                out,
                rec["cache_read_tokens"],
                cache_w,
                cache_w_1h,
            )
            await session.exec(
                update(ModelUsageEvent)
                .where(ModelUsageEvent.id == event_id)
                .values(
                    input_tokens=rec["input_tokens"],
                    cache_read_tokens=rec["cache_read_tokens"],
                    **cost,
                )
            )
            stats["events_corrected"] += 1
    if commit:
        await session.commit()
    return stats


async def reattribute_operator_sessions(
    session: AsyncSession,
    *,
    apply: bool = False,
    since: datetime | None = None,
    claude_projects_root: str | None = None,
    boss_checkout_path: str | None = None,
) -> dict[str, Any]:
    """One-off correction for rows harvested before the lead-dir rule
    (bug found 22.10.2026): host Claude Code lines from the operator's own
    sessions were booked on the lead agent.

    Buckets (rows + list-price USD, ``ts >= since`` when given):
      boss_session_dir          lead rows from the lead's own project dir — kept
      boss_other_sources        lead rows from anywhere else outside
                                ~/.claude/projects (e.g. its legacy config
                                dir) — kept
      operator_session          lead rows from any OTHER ~/.claude/projects
                                dir — moved to agent_id NULL +
                                OPERATOR_SESSION_HARNESS
      already_operator_session  rows already carrying that harness

    Dry run by default: counts only, writes nothing. ``apply=True`` UPDATEs
    the operator_session bucket and commits. Idempotent — a second apply
    finds 0 rows to move. task_id, tokens and cost are never touched.
    """
    from sqlalchemy import and_, func, not_

    root = (claude_projects_root or str(_host_home() / ".claude" / "projects")).rstrip("/") + "/"
    lead_prefix = root + lead_project_dir_name(boss_checkout_path) + "/"

    lead_ids = lead_agent_ids(await _build_agent_slug_map(session))

    window = [ModelUsageEvent.ts >= since] if since is not None else []
    src = ModelUsageEvent.source_file
    is_lead_row = and_(
        ModelUsageEvent.agent_id.in_(lead_ids),  # type: ignore[union-attr]
        ModelUsageEvent.harness == HOST_CLI_HARNESS,
    )
    under_root = src.startswith(root, autoescape=True)
    under_lead_dir = src.startswith(lead_prefix, autoescape=True)
    conditions = {
        "boss_session_dir": and_(is_lead_row, under_lead_dir),
        "boss_other_sources": and_(is_lead_row, not_(under_root)),
        "operator_session": and_(is_lead_row, under_root, not_(under_lead_dir)),
        "already_operator_session": ModelUsageEvent.harness == OPERATOR_SESSION_HARNESS,
    }

    buckets: dict[str, dict[str, Any]] = {}
    for name, cond in conditions.items():
        rows, cost = (
            await session.exec(
                select(func.count(ModelUsageEvent.id), func.sum(ModelUsageEvent.cost_usd))
                .where(cond, *window)
            )
        ).one()
        buckets[name] = {"rows": int(rows or 0), "cost_usd": round(float(cost or 0.0), 2)}

    updated = 0
    if apply and buckets["operator_session"]["rows"]:
        result = await session.exec(
            update(ModelUsageEvent)
            .where(conditions["operator_session"], *window)
            .values(agent_id=None, harness=OPERATOR_SESSION_HARNESS)
        )
        updated = int(result.rowcount or 0)
        await session.commit()

    return {
        "applied": apply,
        "since": since.isoformat() if since else None,
        "lead_session_dir": lead_prefix.rstrip("/"),
        "lead_agent_ids": [str(a) for a in lead_ids],
        "buckets": buckets,
        "updated": updated,
    }


async def _process_grok_file(
    session: AsyncSession,
    path: str,
    sessions_base: str,
    agent_id: Any | None,
    all_prices: list[ModelPrice],
    state_map: dict[str, ModelUsageHarvestState],
    stats: dict[str, int],
    task_workspace_map: dict[str, list[dict[str, Any]]] | None = None,
) -> None:
    """Processes ~/.grok/logs/unified.jsonl (offset resume, same mechanics
    as _process_jsonl_file — reuses model_usage_harvest_state). A source
    outside Argyelan: keyed, booked and named only through usage_scope's
    hashes (file, session id, line key)."""
    stats["files_scanned"] += 1

    try:
        current_mtime = os.path.getmtime(path)
    except OSError:
        return

    key = usage_scope.file_key(path)
    state = await _harvest_state(session, state_map, key, legacy=path)
    if state and state.mtime == current_mtime:
        return

    processed_lines = state.processed_lines if state else 0

    # Truncation guard: unified.jsonl is append-only in normal operation, but
    # a log-rotation or a Grok Build CLI reset could shrink/recreate it. If
    # the stored offset is now past the file's actual line count, reading
    # from that offset would silently yield 0 records forever — reset to 0.
    # (Also blocking I/O — offloaded like the read itself, below.)
    current_total_lines = await asyncio.to_thread(_count_lines, path)
    if processed_lines > current_total_lines:
        logger.warning(
            "_process_grok_file: the log shrank (offset %d > %d lines) — "
            "resetting offset to 0 (truncated/recreated file)",
            processed_lines, current_total_lines,
        )
        processed_lines = 0

    # Blocking file read offloaded to a thread — unified.jsonl only grows,
    # but the watchdog's event loop must never stall on synchronous file I/O.
    stopped: list[int] = []
    records = await asyncio.to_thread(harvest_grok_file, path, processed_lines, stopped=stopped)
    if not records:
        if stopped:
            await _note_failed_read(session, state_map, key, stopped[0])
        else:
            await _update_harvest_state(session, state_map, key, current_mtime, current_total_lines)
        return

    # Batch dedup (same pattern as _process_jsonl_file). The plain line key
    # of rows booked before the keys were hashed counts as booked too.
    for r in records:
        r["legacy_uuid"], r["uuid"] = r["uuid"], usage_scope.line_key(r["uuid"])
    candidate_uuids = [u for r in records for u in (r["uuid"], r["legacy_uuid"])]
    existing_uuids: set[str] = {
        row.message_uuid for row in await _booked_rows(session, ModelUsageEvent.message_uuid, candidate_uuids)
    }
    new_records = [
        r for r in records
        if r["uuid"] not in existing_uuids and r["legacy_uuid"] not in existing_uuids
    ]

    session_index = _build_grok_session_index(sessions_base)
    task_index = _build_grok_task_index(sessions_base)
    task_workspace_map = task_workspace_map or {}

    new_events_count = 0
    for rec in new_records:
        sess_info = session_index.get(rec["sid"])
        if sess_info is None:
            # No summary.json for this sid → no model, cannot attribute cost.
            # Never guess a model — skip, but count it (visible in stats).
            stats["grok_skipped_no_summary"] += 1
            continue

        model = sess_info["model"]
        cwd = sess_info.get("cwd") or ""
        ts = _parse_ts(rec["timestamp"])

        task_id = task_index.get(rec["sid"])
        if task_id is None:
            norm_cwd = _normalize_workspace_path(cwd)
            candidates = task_workspace_map.get(norm_cwd)
            if candidates:
                task_id = _resolve_task_id(candidates, None, ts)

        event = ModelUsageEvent(
            id=uuid.uuid4(),
            agent_id=agent_id,
            task_id=task_id,
            harness="grok",
            model=model,
            provider="xai",
            session_id=usage_scope.session_key(rec["sid"]),
            message_uuid=rec["uuid"],
            input_tokens=rec["input_tokens"],
            output_tokens=rec["output_tokens"],
            cache_read_tokens=rec["cache_read_tokens"],
            cache_write_tokens=rec["cache_write_tokens"],
            **_cost_of_record({**rec, "model": model, "harness": "grok"}, ts, all_prices),
            ts=ts,
            source_file=key,
            origin=usage_scope.ORIGIN_TERMINAL,
        )
        try:
            async with session.begin_nested():
                session.add(event)
            new_events_count += 1
        except IntegrityError:
            logger.debug("harvest(grok): duplicate line — skipped")

    stats["new_events"] += new_events_count

    # Reuse the line count taken before the read (no second blocking pass —
    # the truncation guard above already needed it).
    if stopped:
        await _note_failed_read(session, state_map, key, stopped[0])
    else:
        await _update_harvest_state(session, state_map, key, current_mtime, current_total_lines)


# Hermes source: below this point the state.db is throttled the same way a
# large, expensive re-scan generally should be (review fix, 21.07.).
_HERMES_THROTTLE_SECONDS = 900  # min. gap between two full state.db copies


def _copy_hermes_db(state_db_path: str) -> tuple[str, str]:
    """Copies ONLY state.db to a fresh temp dir and returns
    (tmp_dir, copied_db_path). NEVER open the live file — Hermes writes to it
    continuously.

    Deliberately does NOT copy -wal/-shm (see docker-compose.yml comment —
    those files are never mounted at all after the 21.07. review fix: Docker
    creates a DIRECTORY on the host for a missing bind-mount source, and
    Hermes deletes -wal/-shm itself on a clean shutdown, so a backend
    recreate at the wrong moment would corrupt Hermes' own DB on the host).
    Tradeoff (German note matches the compose comment): events still sitting
    in Hermes' WAL (not yet checkpointed into state.db) lag behind by
    however long it takes Hermes to checkpoint — acceptable for cost
    analytics, not attempted to be avoided here.

    If the copy itself fails, the temp dir is removed before re-raising —
    otherwise a permission error etc. would leak a tmp dir per failed attempt
    (the caller never gets a tmp_dir path back to clean up).
    """
    tmp_dir = tempfile.mkdtemp(prefix="mc_hermes_harvest_")
    try:
        dst_db = os.path.join(tmp_dir, "state.db")
        shutil.copy2(state_db_path, dst_db)
        return tmp_dir, dst_db
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise


def _read_hermes_sessions_sync(
    state_db_path: str, cutoff_ts: float
) -> list[dict[str, Any]] | None:
    """Blocking I/O: copy state.db, query finished sessions (+ each one's
    first user message) from the copy, clean up. Called via
    asyncio.to_thread — never run directly on the event loop, state.db can
    be hundreds of MB.

    Returns None (NOT an empty list — that means "genuinely no sessions in
    the window") when the copy is corrupt/torn (e.g. Hermes mid-WAL-checkpoint
    while we copied). The caller must not persist harvest_state on a None
    result, so the next cycle retries against a (hopefully consistent) copy
    instead of the failure being mistaken for "nothing new" and the mtime
    check silently skipping forever.
    """
    tmp_dir, copied_db = _copy_hermes_db(state_db_path)
    try:
        try:
            conn = sqlite3.connect(f"file:{copied_db}?immutable=1", uri=True)
        except sqlite3.Error as e:
            logger.warning("_read_hermes_sessions_sync: could not open copy: %s", type(e).__name__)
            return None
        try:
            conn.row_factory = sqlite3.Row
            session_rows = conn.execute(
                "SELECT id, model, input_tokens, output_tokens, cache_read_tokens, "
                "cache_write_tokens, reasoning_tokens, billing_provider, cwd, "
                "git_branch, ended_at FROM sessions "
                "WHERE ended_at IS NOT NULL AND ended_at > ?",
                (cutoff_ts,),
            ).fetchall()

            results: list[dict[str, Any]] = []
            for row in session_rows:
                first_user_msg = conn.execute(
                    "SELECT content FROM messages WHERE session_id = ? AND role = 'user' "
                    "ORDER BY timestamp ASC LIMIT 1",
                    (row["id"],),
                ).fetchone()
                results.append({
                    "id": row["id"],
                    "model": row["model"] or "",
                    "input_tokens": row["input_tokens"] or 0,
                    "output_tokens": row["output_tokens"] or 0,
                    "cache_read_tokens": row["cache_read_tokens"] or 0,
                    "cache_write_tokens": row["cache_write_tokens"] or 0,
                    "reasoning_tokens": row["reasoning_tokens"] or 0,
                    "billing_provider": row["billing_provider"],
                    "cwd": row["cwd"],
                    "git_branch": row["git_branch"],
                    "ended_at": row["ended_at"],
                    "first_user_content": first_user_msg["content"] if first_user_msg else None,
                })
            return results
        except sqlite3.DatabaseError as e:
            # Torn copy — Hermes was mid-WAL-checkpoint while we copied the
            # main file. Expected to be rare and transient; skip this cycle.
            logger.warning(
                "_read_hermes_sessions_sync: corrupt/torn copy of the ledger, "
                "skipping this cycle: %s", type(e).__name__,
            )
            return None
        finally:
            conn.close()
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


async def _harvest_hermes(
    session: AsyncSession,
    state_db_path: str,
    agent_id: Any | None,
    all_prices: list[ModelPrice],
    stats: dict[str, int],
    state_map: dict[str, ModelUsageHarvestState],
    task_workspace_map: dict[str, list[dict[str, Any]]] | None = None,
    *,
    cutoff_days: int = 30,
    throttle_seconds: int = _HERMES_THROTTLE_SECONDS,
) -> bool:
    """Reads Hermes' sqlite session ledger and inserts one ModelUsageEvent
    per finished session. No file-offset state in the JSONL sense (the DB
    mutates continuously) — dedup is purely message_uuid-based, so a re-run
    over the same window inserts 0 new rows. Change-detection + a 900s
    throttle guard the 284 MB-and-growing full-file copy this source needs
    per read: mtime-unchanged skips entirely (nothing could have changed),
    and even on a changed mtime we cap how often the expensive copy runs.

    The model_usage_harvest_state row keyed by state_db_path repurposes its
    processed_lines int column to store this source's last-run unix
    timestamp (not a line count — there's no dedicated column and adding one
    means a migration; this comment is the only thing marking the reuse).

    A source outside Argyelan: state key, source_file, session id and line
    key are usage_scope hashes."""
    try:
        current_mtime = os.path.getmtime(state_db_path)
    except OSError:
        return False

    key = usage_scope.file_key(state_db_path)
    state = await _harvest_state(session, state_map, key, legacy=state_db_path)
    now_ts = datetime.now(timezone.utc).timestamp()
    if state:
        if state.mtime == current_mtime:
            return True  # nothing written to state.db since the last read
        last_run_ts = state.processed_lines or 0
        if now_ts - last_run_ts < throttle_seconds:
            return True  # changed, but we copied+read this recently — wait it out

    task_workspace_map = task_workspace_map or {}
    cutoff_ts = (datetime.now(timezone.utc) - timedelta(days=cutoff_days)).timestamp()

    rows = await asyncio.to_thread(_read_hermes_sessions_sync, state_db_path, cutoff_ts)
    if rows is None:
        # Torn/corrupt copy — deliberately do NOT persist state here so the
        # next cycle retries without waiting out the mtime/throttle gate.
        return False

    stats["hermes_sessions_scanned"] += len(rows)
    if not rows:
        await _update_harvest_state(session, state_map, key, current_mtime, int(now_ts))
        return True

    # A row booked before the keys were hashed carries the plain key.
    candidate_uuids = [
        u for row in rows
        for u in (f"hermes:{row['id']}", usage_scope.line_key(f"hermes:{row['id']}"))
    ]
    existing = {
        row.message_uuid for row in await _booked_rows(session, ModelUsageEvent.message_uuid, candidate_uuids)
    }

    new_events_count = 0
    for row in rows:
        legacy_uuid = f"hermes:{row['id']}"
        message_uuid = usage_scope.line_key(legacy_uuid)
        if message_uuid in existing or legacy_uuid in existing:
            continue

        model = row["model"]
        ts = datetime.fromtimestamp(row["ended_at"], tz=timezone.utc)

        task_id = (
            _extract_task_id(row["first_user_content"])
            if row["first_user_content"]
            else None
        )
        if task_id is None:
            norm_cwd = _normalize_workspace_path(row["cwd"] or "")
            candidates = task_workspace_map.get(norm_cwd)
            if candidates:
                task_id = _resolve_task_id(candidates, row["git_branch"], ts)

        # Billing convention: reasoning_tokens is a distinct sqlite column
        # here (unlike Grok, where it's already folded into completion_tokens)
        # but still billed as output.
        output_tokens = row["output_tokens"] + row["reasoning_tokens"]

        # One row is a whole session: no request size, the price for every size.
        cost = cost_columns(
            match_price(model, ts, all_prices) if model else None,
            row["input_tokens"],
            output_tokens,
            row["cache_read_tokens"],
            row["cache_write_tokens"],
        )

        # sessions.billing_provider is Hermes' own authoritative provider
        # label when set — only fall back to the model-name heuristic
        # without it.
        provider = row["billing_provider"] or (_provider_from_model(model) if model else None)

        event = ModelUsageEvent(
            id=uuid.uuid4(),
            agent_id=agent_id,
            task_id=task_id,
            harness="hermes",
            model=model,
            provider=provider,
            session_id=usage_scope.session_key(row["id"]),
            message_uuid=message_uuid,
            input_tokens=row["input_tokens"],
            output_tokens=output_tokens,
            cache_read_tokens=row["cache_read_tokens"],
            cache_write_tokens=row["cache_write_tokens"],
            **cost,
            ts=ts,
            source_file=key,
            origin=usage_scope.ORIGIN_TERMINAL,
        )
        try:
            async with session.begin_nested():
                session.add(event)
            new_events_count += 1
        except IntegrityError:
            logger.debug("harvest(hermes): duplicate session — skipped")

    stats["new_events"] += new_events_count

    await _update_harvest_state(session, state_map, key, current_mtime, int(now_ts))
    return True
