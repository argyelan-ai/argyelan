"""The "count everything on this machine" switch (usage scope).

Default off: only Argyelan's own traffic is read. The host's Claude Code
transcripts, Grok's log, the Hermes ledger are never opened, the box ledger
books no hours. On: they are read in full and booked as ``origin=terminal``
without a folder name, a path or a session id in any row, state or log line.
Off again: reading stops, what was booked stays.

All paths live under tmp_path; names are synthetic.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import logging
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlmodel import select

from app.models.app_setting import AppSetting
from app.models.model_usage import ModelUsageEvent, ModelUsageHarvestState
from app.models.runtime_token import RuntimeTokenCounter, RuntimeTokenHour
from app.services import usage_scope
from app.services.token_harvester import encode_cwd, run_harvest

# A folder name nobody would guess; it must never be found in the DB or log.
MARKER = "Zq7SecretFolderX9"


def _line(uuid_: str, cwd: str, *, sid: str = "sess-1", branch: str | None = "main",
          ts: str = "2026-12-20T10:00:00.000Z") -> str:
    d = {
        "type": "assistant", "uuid": uuid_, "sessionId": sid, "timestamp": ts, "cwd": cwd,
        "message": {
            "id": f"msg-{uuid_}", "role": "assistant", "model": "claude-opus-5",
            "usage": {"input_tokens": 10, "output_tokens": 5,
                      "cache_read_input_tokens": 100, "cache_creation_input_tokens": 50},
        },
    }
    if branch is not None:
        d["gitBranch"] = branch
    return json.dumps(d)


def _append(path: Path, *lines: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        f.write("".join(line + "\n" for line in lines))


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HOME_HOST", str(h))
    from app.config import settings

    monkeypatch.setattr(settings, "mc_checkout_path", "", raising=False)
    return h


def _private_file(home: Path) -> Path:
    cwd = str(home / "Private" / MARKER)
    return home / ".claude" / "projects" / encode_cwd(cwd) / f"{MARKER}-session.jsonl"


def _agent_file(tmp_path: Path) -> Path:
    return tmp_path / "agents" / "rex" / "claude-config" / "projects" / "proj" / "a.jsonl"


async def _harvest(session, home: Path, tmp_path: Path, **kw) -> dict:
    return await run_harvest(
        session,
        agent_base_paths=[str(tmp_path / "agents")],
        boss_base_paths=[str(home / ".claude" / "projects")],
        agent_slug_map={},
        task_workspace_map={},
        grok_log_path=str(tmp_path / "grok" / "unified.jsonl"),
        grok_sessions_path=str(tmp_path / "grok" / "sessions"),
        hermes_state_db_path=str(tmp_path / "hermes" / "state.db"),
        heads_root=str(tmp_path / "no-heads"),
        **kw,
    )


async def _rows(session) -> dict[str, ModelUsageEvent]:
    return {e.message_uuid: e for e in (await session.exec(select(ModelUsageEvent))).all()}


async def _states(session) -> list[ModelUsageHarvestState]:
    return list((await session.exec(select(ModelUsageHarvestState))).all())


async def _assert_marker_nowhere(session, caplog) -> None:
    for row in (await session.exec(select(ModelUsageEvent))).all():
        assert MARKER not in json.dumps(row.model_dump(), default=str), row.message_uuid
    for st in await _states(session):
        assert MARKER not in json.dumps(st.model_dump(), default=str)
    # Argyelan's own log lines. SQLAlchemy's statement echo (off in
    # production, its logger defaults to WARNING) and the SQLite test driver
    # print query parameters.
    for rec in caplog.records:
        if not rec.name.startswith(("sqlalchemy", "aiosqlite")):
            assert MARKER not in rec.getMessage(), rec.name


# ── the setting ───────────────────────────────────────────────────────────


async def test_switch_is_off_by_default_and_follows_the_saved_value(session):
    assert await usage_scope.machine_enabled(session) is False
    await usage_scope.set_machine(session, True)
    assert await usage_scope.machine_enabled(session) is True
    await usage_scope.set_machine(session, False)
    assert await usage_scope.machine_enabled(session) is False


async def test_ending_clearing_and_ending_again_updates_the_setting_in_utc(session, monkeypatch):
    first = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)
    seen_now = []

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            seen_now.append(tz)
            return cls(2026, 12, 20, 12, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(usage_scope, "datetime", FixedDateTime)
    assert await usage_scope.set_source_ended(session, "terminal", True, at=first) == first
    assert await usage_scope.set_source_ended(session, "terminal", False) is None
    again = await usage_scope.set_source_ended(session, "terminal", True)
    assert again == datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    assert seen_now == [timezone.utc]
    rows = (await session.exec(select(AppSetting).where(AppSetting.key == usage_scope.ENDED_KEY))).all()
    assert len(rows) == 1
    assert json.loads(rows[0].value) == {"terminal": "2026-12-20T12:00:00+00:00"}


# ── off: nothing outside Argyelan is read ─────────────────────────────────


async def test_off_reads_no_outside_source_and_still_counts_argyelan(session, home, tmp_path):
    cwd = str(home / "Private" / MARKER)
    _append(_private_file(home), _line("priv-1", cwd))
    # Even an MC-looking terminal line is outside Argyelan: not read either.
    mc = home / ".claude" / "projects" / encode_cwd(str(home / "mission-control")) / "op.jsonl"
    _append(mc, _line("op-1", str(home / "mission-control"), branch="task/x"))
    _append(_agent_file(tmp_path), _line("chat-1", "/work/mission-control"))

    await _harvest(session, home, tmp_path)

    rows = await _rows(session)
    assert set(rows) == {"chat-1"}
    assert rows["chat-1"].origin == "chat"
    # "not even read": no harvest state for any outside file.
    keys = [s.file_path for s in await _states(session)]
    assert keys == [str(_agent_file(tmp_path))]


# ── on: everything, without a name ────────────────────────────────────────


async def test_on_counts_every_terminal_line_without_any_name(session, home, tmp_path, caplog):
    await usage_scope.set_machine(session, True)
    cwd = str(home / "Private" / MARKER)
    _append(_private_file(home), _line("priv-1", cwd, sid=f"{MARKER}-sid", branch=f"{MARKER}/b"))

    with caplog.at_level(logging.DEBUG):
        await _harvest(session, home, tmp_path)

    row = (await _rows(session))["priv-1"]
    assert row.origin == "terminal"
    assert row.agent_id is None and row.task_id is None
    assert row.source_file.startswith(usage_scope.TERMINAL_KEY_PREFIX)
    assert row.session_id == usage_scope.session_key(f"{MARKER}-sid")
    assert [s.file_path for s in await _states(session)] == [usage_scope.file_key(str(_private_file(home)))]
    await _assert_marker_nowhere(session, caplog)


async def test_on_then_off_stops_reading_and_keeps_what_was_counted(session, home, tmp_path):
    cwd = str(home / "Private" / MARKER)
    f = _private_file(home)
    await usage_scope.set_machine(session, True)
    _append(f, _line("t-1", cwd))
    await _harvest(session, home, tmp_path)

    await usage_scope.set_machine(session, False)
    _append(f, _line("t-2", cwd, ts="2026-12-20T11:00:00.000Z"))
    await _harvest(session, home, tmp_path)
    assert set(await _rows(session)) == {"t-1"}

    # On again: the line written meanwhile is counted, once.
    await usage_scope.set_machine(session, True)
    await _harvest(session, home, tmp_path)
    await _harvest(session, home, tmp_path)
    assert set(await _rows(session)) == {"t-1", "t-2"}


async def test_twice_is_once(session, home, tmp_path):
    await usage_scope.set_machine(session, True)
    _append(_private_file(home), _line("t-1", str(home / "Private" / MARKER)))
    first = await _harvest(session, home, tmp_path)
    # A changed mtime forces a re-read from the stored offset.
    import os
    os.utime(_private_file(home), (1, 1))
    second = await _harvest(session, home, tmp_path)
    assert first["new_events"] == 1 and second["new_events"] == 0
    assert len(await _rows(session)) == 1


async def test_a_state_keyed_by_the_plain_path_is_continued_not_reread(session, home, tmp_path):
    """Installs that read ~/.claude before this change keep a state row per
    file under its full path. Switching on must continue at that offset (the
    past is re-read only in its own guarded step) and replace the path."""
    cwd = str(home / "Private" / MARKER)
    f = _private_file(home)
    _append(f, _line("old-1", cwd), _line("old-2", cwd))
    session.add(ModelUsageHarvestState(file_path=str(f), mtime=0.0, processed_lines=2))
    await session.commit()
    _append(f, _line("new-1", cwd, ts="2026-12-20T12:00:00.000Z"))

    await usage_scope.set_machine(session, True)
    await _harvest(session, home, tmp_path)

    assert set(await _rows(session)) == {"new-1"}
    states = await _states(session)
    assert [(s.file_path, s.processed_lines) for s in states] == [(usage_scope.file_key(str(f)), 3)]


async def test_unchanged_file_with_plain_path_state_loses_the_path_too(session, home, tmp_path):
    import os

    f = _private_file(home)
    _append(f, _line("old-1", str(home / "Private" / MARKER)))
    session.add(ModelUsageHarvestState(file_path=str(f), mtime=os.path.getmtime(f), processed_lines=1))
    await session.commit()

    await usage_scope.set_machine(session, True)
    await _harvest(session, home, tmp_path)
    assert [s.file_path for s in await _states(session)] == [usage_scope.file_key(str(f))]
    assert await _rows(session) == {}


async def test_a_plain_path_state_left_beside_the_hashed_one_is_removed(session, home, tmp_path):
    import os

    f = _private_file(home)
    _append(f, _line("old-1", str(home / "Private" / MARKER)))
    session.add_all([
        ModelUsageHarvestState(file_path=str(f), mtime=0.0, processed_lines=1),
        ModelUsageHarvestState(file_path=usage_scope.file_key(str(f)), mtime=os.path.getmtime(f), processed_lines=1),
    ])
    await session.commit()

    await usage_scope.set_machine(session, True)
    await _harvest(session, home, tmp_path)
    assert [s.file_path for s in await _states(session)] == [usage_scope.file_key(str(f))]


async def test_grok_and_hermes_look_up_their_rows_in_pieces(session, home, tmp_path, monkeypatch):
    """A statement takes at most 32,767 parameters: the booked-row lookups go
    in pieces of ``_LOOKUP_CHUNK`` (here 1, so two keys per record need two)."""
    from sqlalchemy import event

    from app.services import token_harvester

    _grok(tmp_path)
    _hermes(tmp_path)
    monkeypatch.setattr(token_harvester, "_LOOKUP_CHUNK", 1)
    widest = []

    def count(conn, cursor, statement, parameters, context, executemany):
        if "message_uuid IN" in statement and not executemany:
            widest.append(statement.split("message_uuid IN", 1)[1].split(")", 1)[0].count("?")
                          + statement.split("message_uuid IN", 1)[1].split(")", 1)[0].count("$"))

    engine = session.bind.sync_engine if hasattr(session.bind, "sync_engine") else session.bind
    event.listen(engine, "before_cursor_execute", count)
    try:
        await usage_scope.set_machine(session, True)
        stats = await _harvest(session, home, tmp_path)
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert stats["new_events"] == 2
    assert widest and max(widest) == 1


def _omp_line() -> str:
    from tests.test_token_harvester import _make_omp_line

    return _make_omp_line(response_id=None, timestamp="2026-12-20T10:00:00.000Z")


async def test_an_omp_line_outside_argyelan_keeps_no_file_name_in_its_key(session, home, tmp_path, caplog):
    """omp keys a line "<file stem>:<id>" — outside Argyelan the stem names
    the session, so the key is hashed."""
    f = _private_file(home)
    _append(f, _omp_line())
    await usage_scope.set_machine(session, True)
    with caplog.at_level(logging.DEBUG):
        await _harvest(session, home, tmp_path)
    (row,) = (await _rows(session)).values()
    assert row.message_uuid == usage_scope.line_key(f"{f.stem}:74f7a91e")
    await _assert_marker_nowhere(session, caplog)


async def test_an_omp_line_booked_under_its_plain_key_is_not_booked_again(session, home, tmp_path):
    f = _private_file(home)
    _append(f, _omp_line())
    session.add(ModelUsageEvent(
        harness="operator-session", model="m", session_id="s", message_uuid=f"{f.stem}:74f7a91e",
        ts=datetime(2026, 12, 20, tzinfo=timezone.utc), source_file="/old", origin="terminal",
    ))
    await session.commit()
    await usage_scope.set_machine(session, True)
    stats = await _harvest(session, home, tmp_path)
    assert stats["new_events"] == 0
    assert len(await _rows(session)) == 1


async def test_backfill_button_never_rereads_an_outside_source(auth_client, session, home, tmp_path):
    """The admin backfill resets read offsets to 0. For a source outside
    Argyelan that would book the past — also lines the old filter skipped —
    so those offsets stay; Argyelan's own files are still reset."""
    cwd = str(home / "Private" / MARKER)
    f = _private_file(home)
    _append(f, _line("skipped-long-ago", cwd))
    agent = _agent_file(tmp_path)
    _append(agent, _line("chat-1", "/work/mission-control"))
    session.add_all([
        # Read before ADR-125: the private line was skipped, the offset moved on.
        ModelUsageHarvestState(file_path=str(f), mtime=0.0, processed_lines=1),
        ModelUsageHarvestState(file_path=usage_scope.file_key("/elsewhere.jsonl"), mtime=0.0, processed_lines=7),
        ModelUsageHarvestState(file_path=str(agent), mtime=0.0, processed_lines=1),
    ])
    await session.commit()
    await usage_scope.set_machine(session, True)

    resp = await auth_client.post("/api/v1/admin/usage/backfill-attribution")
    assert resp.status_code == 200
    assert resp.json()["reset_file_count"] == 1
    assert resp.json()["skipped_outside_count"] == 2

    await _harvest(session, home, tmp_path)
    assert set(await _rows(session)) == {"chat-1"}
    states = {s.file_path: s.processed_lines for s in await _states(session)}
    assert states[usage_scope.file_key(str(f))] == 1
    assert states[usage_scope.file_key("/elsewhere.jsonl")] == 7


# ── Grok and Hermes follow the same switch ────────────────────────────────


def _grok(tmp_path: Path) -> None:
    from tests.test_token_harvester import _GROK_REAL_LINE, _GROK_REAL_SUMMARY

    log = tmp_path / "grok" / "unified.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text(_GROK_REAL_LINE + "\n")
    sess = tmp_path / "grok" / "sessions" / f"%2FUsers%2Fop%2F{MARKER}" / "019f4dd6-6505-7510-b05c-b6dfc47a2c2d"
    sess.mkdir(parents=True)
    summary = dict(_GROK_REAL_SUMMARY)
    summary["info"] = dict(summary["info"], cwd=f"/Users/op/{MARKER}")
    (sess / "summary.json").write_text(json.dumps(summary))


def _hermes(tmp_path: Path) -> None:
    from tests.test_token_harvester import _make_hermes_db

    db = tmp_path / "hermes" / "state.db"
    db.parent.mkdir(parents=True)
    _make_hermes_db(db)
    now = datetime.now(timezone.utc).timestamp()
    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO sessions (id, source, model, started_at, ended_at, input_tokens, output_tokens, "
        "cache_read_tokens, cache_write_tokens, cwd, git_branch) "
        "VALUES (?, 'cli', 'some-model', ?, ?, 1000, 200, 50, 0, ?, 'main')",
        (f"{MARKER}-h1", now - 3600, now, f"/Users/op/{MARKER}"),
    )
    conn.commit()
    conn.close()


async def test_grok_and_hermes_are_read_only_when_on(session, home, tmp_path, caplog):
    _grok(tmp_path)
    _hermes(tmp_path)
    await _harvest(session, home, tmp_path)
    assert await _rows(session) == {}
    assert await _states(session) == []

    await usage_scope.set_machine(session, True)
    with caplog.at_level(logging.DEBUG):
        await _harvest(session, home, tmp_path)
    rows = list((await _rows(session)).values())
    assert sorted(r.harness for r in rows) == ["grok", "hermes"]
    assert {r.origin for r in rows} == {"terminal"}
    assert all(r.source_file.startswith(usage_scope.TERMINAL_KEY_PREFIX) for r in rows)
    grok = next(r for r in rows if r.harness == "grok")
    assert grok.session_id == usage_scope.session_key("019f4dd6-6505-7510-b05c-b6dfc47a2c2d")
    await _assert_marker_nowhere(session, caplog)


async def test_grok_and_hermes_rows_booked_under_the_plain_key_are_not_booked_again(
    session, home, tmp_path
):
    """Rows from before the keys were hashed carry ``grok:<sid>:...`` and
    ``hermes:<sid>``. Read again (Hermes re-reads 30 days every time; a lost
    state re-reads Grok's log), they must count once."""
    _grok(tmp_path)
    _hermes(tmp_path)
    legacy = ("grok:019f4dd6-6505-7510-b05c-b6dfc47a2c2d:2026-07-10T21:02:09.251Z:1",
              f"hermes:{MARKER}-h1")
    for key in legacy:
        session.add(ModelUsageEvent(
            harness=key.split(":")[0], model="m", session_id="s", message_uuid=key,
            ts=datetime(2026, 7, 10, tzinfo=timezone.utc), source_file="/old", origin="terminal",
        ))
    await session.commit()

    await usage_scope.set_machine(session, True)
    stats = await _harvest(session, home, tmp_path)
    assert stats["new_events"] == 0
    assert sorted(await _rows(session)) == sorted(legacy)


# ── the key, the logs, the shared settings table ──────────────────────────


def test_the_stand_in_is_keyed_by_the_server_secret(monkeypatch):
    """A plain hash of a folder name can be reproduced by guessing names; only
    a key the install keeps secret hides them."""
    from app.config import settings

    path = f"/Users/op/{MARKER}/s.jsonl"
    first = usage_scope.file_key(path)
    for plain in (hashlib.sha256(path.encode()).hexdigest(),
                  hashlib.sha256(f"mc-usage-file:{path}".encode()).hexdigest()):
        assert plain not in first
    monkeypatch.setattr(settings, "secrets_encryption_key", "another-secret-for-this-test")
    assert usage_scope.file_key(path) != first
    assert usage_scope.session_key("s1") != usage_scope.session_key("s2")


async def test_a_failing_outside_source_logs_no_path(session, home, tmp_path, caplog, monkeypatch):
    from app.services import token_harvester

    async def boom(*args, **kwargs):
        raise OSError(2, "No such file", kwargs.get("path", ""))

    _append(_private_file(home), _line("x", "/w"))
    await usage_scope.set_machine(session, True)
    monkeypatch.setattr(token_harvester, "_process_jsonl_file", boom)
    with caplog.at_level(logging.DEBUG, logger="mc.token_harvester"):
        stats = await _harvest(session, home, tmp_path)
    assert stats["source_errors"] == 1
    assert MARKER not in caplog.text


def test_an_unreadable_transcript_logs_no_path(tmp_path, caplog):
    from app.services.token_harvester import harvest_file

    unreadable = tmp_path / MARKER / "s.jsonl"
    unreadable.mkdir(parents=True)  # a directory: open() raises an OSError
    with caplog.at_level(logging.WARNING, logger="mc.token_harvester"):
        assert harvest_file(str(unreadable), 0) == []
    assert "OS error" in caplog.text
    assert MARKER not in caplog.text


def test_the_missing_lead_dir_warning_names_no_host_path(tmp_path, caplog):
    from app.services import token_harvester

    token_harvester._warned_missing_lead_dirs.clear()
    base = tmp_path / MARKER / ".claude" / "projects"
    (base / "some-session-dir").mkdir(parents=True)
    with caplog.at_level(logging.WARNING, logger="mc.token_harvester"):
        token_harvester._warn_if_lead_dir_missing(base, base / "lead-dir")
    assert "lead's session dir" in caplog.text
    assert MARKER not in caplog.text and str(tmp_path) not in caplog.text


async def test_the_switch_is_no_unknown_channel_setting(session, caplog):
    from app.services import channel_config

    await usage_scope.set_machine(session, True)
    with caplog.at_level(logging.WARNING):
        out = await channel_config.stored_overrides(session)
    assert usage_scope.MACHINE_KEY not in out
    assert usage_scope.MACHINE_KEY not in caplog.text


# ── every writer says where a row came from ───────────────────────────────


def test_every_usage_row_writer_sets_an_origin():
    import re

    app_dir = Path(__file__).resolve().parents[1] / "app"
    missing = []
    for path in app_dir.rglob("*.py"):
        if path.parts[-2:] == ("models", "model_usage.py"):
            continue
        text = path.read_text()
        for m in re.finditer(r"ModelUsageEvent\(", text):
            depth, i = 0, m.end() - 1
            while True:
                depth += {"(": 1, ")": -1}.get(text[i], 0)
                if depth == 0:
                    break
                i += 1
            if "origin=" not in text[m.end():i]:
                missing.append(f"{path.relative_to(app_dir)}:{text[:m.start()].count(chr(10)) + 1}")
    assert missing == []


# ── the content gate stays what it was ────────────────────────────────────


def test_the_lead_chat_content_gate_is_word_for_word_unchanged():
    """``_should_attribute_boss_path`` also decides which lead-chat lines may
    be SHOWN (transcript_chat.transcript_allowed). Counting more must never
    loosen it: only the harvester stopped calling it."""
    from app.services.token_harvester import _should_attribute_boss_path

    src = inspect.getsource(_should_attribute_boss_path)
    assert hashlib.sha256(src.encode()).hexdigest() == (
        "3567bb659cd870138c39ff6f9ebc6fe58327d9bf4fd17105178e35998bd0b6d2"
    ), "changed: this function gates chat CONTENT, see transcript_chat.transcript_allowed"


async def test_lead_chat_hides_a_private_transcript_even_with_the_switch_on(session, tmp_path):
    from app.services.transcript_chat import transcript_allowed

    await usage_scope.set_machine(session, True)
    lead = SimpleNamespace(slug="boss", agent_runtime="host")
    private = tmp_path / "p.jsonl"
    private.write_text(_line("p-1", f"/Users/op/{MARKER}", branch="main") + "\n")
    mc = tmp_path / "m.jsonl"
    mc.write_text(_line("m-1", "/Users/op/Workspace/mission-control", branch="main") + "\n")
    assert transcript_allowed(lead, private) is False
    assert transcript_allowed(lead, mc) is True


# ── box ledger ────────────────────────────────────────────────────────────


HOST = uuid.UUID("00000000-0000-4000-8000-0000000000cc")
T0 = datetime(2026, 12, 20, 10, 0, 30, tzinfo=timezone.utc)


def _c(p, c, g):
    return {"prompt": p, "cached": c, "generated": g}


def _ledger(session):
    from contextlib import asynccontextmanager

    from app.services.runtime_token_ledger import TokenLedger

    @asynccontextmanager
    async def factory():
        yield session

    return TokenLedger(flush_interval=1, session_factory=factory)


async def _hours(session):
    return list((await session.exec(select(RuntimeTokenHour))).all())


async def test_box_ledger_books_nothing_while_off(session):
    ledger = _ledger(session)
    await ledger.observe(HOST, "vllm", _c(1000, 0, 10), T0)
    await ledger.observe(HOST, "vllm", _c(5000, 0, 90), T0 + timedelta(seconds=5))
    assert await _hours(session) == []
    # Not even a first sighting: Insights must not show a box it never counted.
    assert (await session.exec(select(RuntimeTokenCounter))).all() == []


async def test_box_ledger_books_when_on_and_skips_what_ran_while_off(session):
    await usage_scope.set_machine(session, True)
    ledger = _ledger(session)
    await ledger.observe(HOST, "vllm", _c(1000, 0, 10), T0)
    await ledger.observe(HOST, "vllm", _c(1500, 0, 20), T0 + timedelta(seconds=5))
    assert [(h.prompt_tokens, h.generated_tokens) for h in await _hours(session)] == [(500, 10)]

    # Off: the box keeps counting, nothing is booked.
    await usage_scope.set_machine(session, False)
    await ledger.observe(HOST, "vllm", _c(9500, 0, 820), T0 + timedelta(seconds=10))
    # On again: only growth after this point counts, never the off period
    # (it would land in one hour and count Argyelan's own box work twice).
    await usage_scope.set_machine(session, True)
    await ledger.observe(HOST, "vllm", _c(9600, 0, 830), T0 + timedelta(seconds=15))
    assert [(h.prompt_tokens, h.generated_tokens) for h in await _hours(session)] == [(600, 20)]
    # The hour remembers that part of it went uncounted (usage_overview drops its shortfall).
    assert [h.uncounted for h in await _hours(session)] == [True]


async def test_an_off_hour_with_box_work_is_marked_and_an_idle_one_leaves_no_row(session):
    from app.services.runtime_token_ledger import book_counters

    await book_counters(session, host_id=HOST, engine="vllm", counters=_c(1000, 0, 10), at=T0)
    later = T0 + timedelta(hours=1)
    await book_counters(session, host_id=HOST, engine="vllm", counters=_c(1000, 0, 10), at=later,
                        book_hours=False, model="m")
    assert await _hours(session) == []
    await book_counters(session, host_id=HOST, engine="vllm", counters=_c(4000, 0, 70), at=later,
                        book_hours=False, model="m")
    assert [(h.hour.replace(tzinfo=timezone.utc), h.model, h.prompt_tokens, h.generated_tokens, h.uncounted)
            for h in await _hours(session)] == [(later.replace(minute=0, second=0, microsecond=0), "m", 0, 0, True)]


# ── the endpoint ──────────────────────────────────────────────────────────


async def _login_as(client, role: str) -> None:
    from sqlmodel.ext.asyncio.session import AsyncSession

    from app.auth import create_access_token
    from app.models.user import User
    from tests.conftest import test_engine

    uid = uuid.uuid4()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(User(id=uid, email=f"{role}-{uid.hex[:6]}@mc.local", name=role, role=role, is_active=True))
        await s.commit()
    client.headers["Authorization"] = f"Bearer {create_access_token(str(uid), role)}"


@pytest.mark.parametrize("role", ["viewer", "operator"])
async def test_only_an_admin_reads_or_sets_the_switch(client, role):
    await _login_as(client, role)
    assert (await client.get("/api/v1/intelligence/usage-scope")).status_code == 403
    resp = await client.put("/api/v1/intelligence/usage-scope", json={"machine": True})
    assert resp.status_code == 403
    await _login_as(client, "admin")
    assert (await client.get("/api/v1/intelligence/usage-scope")).json()["machine"] is False


async def test_admin_sets_and_reads_the_switch(auth_client, home):
    resp = await auth_client.get("/api/v1/intelligence/usage-scope")
    assert resp.status_code == 200
    body = resp.json()
    assert body["machine"] is False
    # A fresh install has nothing mounted: every reader says so.
    assert body["readers"] == [
        {"id": "claude", "readable": False},
        {"id": "grok", "readable": False},
        {"id": "hermes", "readable": False},
        {"id": "boxes", "readable": False},
    ]

    (home / ".claude" / "projects").mkdir(parents=True)
    resp = await auth_client.put("/api/v1/intelligence/usage-scope", json={"machine": True})
    assert resp.status_code == 200
    assert resp.json()["machine"] is True
    assert resp.json()["readers"][0] == {"id": "claude", "readable": True}
    assert (await auth_client.get("/api/v1/intelligence/usage-scope")).json()["machine"] is True

    resp = await auth_client.put("/api/v1/intelligence/usage-scope", json={"machine": "yes"})
    assert resp.status_code == 422
