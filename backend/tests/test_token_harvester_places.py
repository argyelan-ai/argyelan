"""The token harvester reads the omp sessions of chats with their own place.

A place's folders are hostile (ADR-121 §7): only omp's own session files
directly in ``places/<id>/omp/<cwd>/`` are read, never a link, never ``.mc/``,
``journal/``, ``previews/`` or ``work/``. Rows are Argyelan's own (``origin``
chat), booked on the chat's agent when it has one and always ``harness=omp``.
An orphan place (its chat is gone) still counts as a chat.
"""
from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy.exc import OperationalError
from sqlmodel import select

from app.models.chat_place import ChatPlace
from app.models.chat_record import Chat
from app.models.model_usage import ModelUsageEvent, ModelUsageHarvestState
from app.models.usage_read import UsageRead
from app.services import token_harvester
from app.services.token_harvester import _count_lines, _place_omp_session_files, harvest_file, run_harvest
from tests.test_token_harvester import _make_omp_line

pytestmark = pytest.mark.asyncio

TS = "2026-12-22T09:00:00.000Z"


def _omp(short_id: str) -> str:
    return _make_omp_line(short_id=short_id, response_id=None, timestamp=TS)


def _place_file(root: Path, place_id, lines: list[str] | str, *,
                folder: str = "--workspace--", name: str | None = None) -> Path:
    sid = uuid.uuid4()
    target = root / str(place_id) / "omp" / folder
    target.mkdir(parents=True, exist_ok=True)
    path = target / (name or f"2026-12-22T09-00-00-000Z_{sid}.jsonl")
    path.write_text("".join(line + "\n" for line in lines) if isinstance(lines, list) else lines)
    return path


async def _harvest(session, root: Path, **kw) -> dict:
    return await run_harvest(
        session,
        machine=False,
        agent_base_paths=[str(root.parent / "no-agents")],
        boss_base_paths=[],
        grok_log_path=str(root.parent / "no-grok"),
        grok_sessions_path=str(root.parent / "no-grok-sessions"),
        hermes_state_db_path=str(root.parent / "no-hermes.db"),
        heads_root=str(root.parent / "no-heads"),
        places_root=str(root),
        agent_slug_map={},
        task_workspace_map={},
        **kw,
    )


async def _events(session) -> list[ModelUsageEvent]:
    return list((await session.exec(select(ModelUsageEvent))).all())


async def test_direct_place_omp_session_is_booked_as_chat_once(session, tmp_path):
    root = tmp_path / "places"
    place_id = uuid.uuid4()
    _place_file(root, place_id, [_omp("p1")])

    stats = await _harvest(session, root)
    assert stats["new_events"] == 1
    row = (await _events(session))[0]
    assert row.origin == "chat"
    assert row.harness == "omp"
    assert row.agent_id is None
    assert "_" not in row.session_id  # bare uuid stored, never the stem

    # Already there: read once, and the second pass finds nothing new.
    stats2 = await _harvest(session, root)
    assert stats2["new_events"] == 0
    assert len(await _events(session)) == 1


async def test_place_books_the_agent_of_its_chat(session, tmp_path, make_agent):
    root = tmp_path / "places"
    place_id = uuid.uuid4()
    agent = await make_agent(name="Place Agent", slug="place-agent", harness="omp")
    session.add(ChatPlace(id=place_id))
    session.add(Chat(title="place", harness="omp", place_id=place_id, legacy_agent_id=agent.id))
    await session.commit()
    _place_file(root, place_id, [_omp("p2")])

    await _harvest(session, root)
    row = (await _events(session))[0]
    assert row.agent_id == agent.id
    assert row.harness == "omp"
    assert row.origin == "chat"


async def test_place_without_chat_still_counts_as_chat(session, tmp_path):
    root = tmp_path / "places"
    place_id = uuid.uuid4()
    _place_file(root, place_id, [_omp("p3")])

    await _harvest(session, root)
    rows = await _events(session)
    assert len(rows) == 1
    assert rows[0].agent_id is None
    assert rows[0].origin == "chat"
    # An installation with places and no agent folders was read.
    assert await session.get(UsageRead, "chats") is not None


async def test_only_omp_direct_folder_files_and_never_work_or_mc_subfolders(session, tmp_path):
    root = tmp_path / "places"
    place_id = uuid.uuid4()
    base = _place_file(root, place_id, [_omp("own")])
    folder = base.parent

    # Subfolders named .mc/journal/previews are never session folders; a
    # helper session sits one level deeper and is read; two levels deeper is not.
    for sub in (".mc", "journal", "previews", "helper"):
        d = folder / sub
        d.mkdir(parents=True, exist_ok=True)
        (d / "2026-12-22T09-00-00-000Z_x.jsonl").write_text(
            _omp(f"sub-{sub}") + "\n")
    deeper = folder / "helper" / "deeper"
    deeper.mkdir(parents=True)
    (deeper / "2026-12-22T09-00-00-000Z_deep.jsonl").write_text(
        _omp("deep") + "\n")
    # Not directly under omp/: a file at omp/ level is ignored.
    (folder.parent / "2026-12-22T09-00-00-000Z_root.jsonl").write_text(
        _omp("root") + "\n")
    # The user's project may contain any .jsonl and is never scanned.
    work = root / str(place_id) / "work" / "folder"
    work.mkdir(parents=True)
    (work / "2026-12-22T09-00-00-000Z_work.jsonl").write_text(
        _omp("work") + "\n")

    await _harvest(session, root)
    ids = sorted(e.message_uuid.rsplit(":", 1)[-1] for e in await _events(session))
    assert ids == ["own", "sub-helper"]


async def test_place_symlinks_are_never_followed_and_bad_lines_do_not_stop_it(session, tmp_path):
    root = tmp_path / "places"
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.jsonl"
    secret.write_text(_omp("leak") + "\n")

    place_id = uuid.uuid4()
    base = _place_file(root, place_id, [_omp("good")])
    folder = base.parent
    # A linked file, a linked folder at the cwd level, and a whole omp link.
    (folder / "link.jsonl").symlink_to(secret)
    linked_dir = outside / "linked-folder"
    linked_dir.mkdir()
    (linked_dir / "2026-12-22T09-00-00-000Z_l.jsonl").write_text(
        _omp("leak-dir") + "\n")
    (folder.parent / "linked").symlink_to(linked_dir, target_is_directory=True)

    # A link as the place's omp folder: must not be followed either.
    other_place = uuid.uuid4()
    linked_omp = outside / "linked-omp"
    (linked_omp / "folder").mkdir(parents=True)
    (linked_omp / "folder" / "2026-12-22T09-00-00-000Z_o.jsonl").write_text(
        _omp("leak-omp") + "\n")
    (root / str(other_place)).mkdir(parents=True)
    (root / str(other_place) / "omp").symlink_to(linked_omp, target_is_directory=True)

    # Broken, huge and never-ending lines in the real file around the good one.
    broken = folder / "2026-12-22T09-00-00-000Z_mixed.jsonl"
    huge = "x" * (2 * 1024 * 1024)
    broken.write_text(
        "{not json}\n"
        + huge + "\n"
        + _omp("after-huge") + "\n"
        + _omp("unterminated")
    )

    await _harvest(session, root)
    ids = {e.message_uuid.rsplit(":", 1)[-1] for e in await _events(session)}
    assert "leak" not in ids and "leak-dir" not in ids and "leak-omp" not in ids
    assert "good" in ids and "after-huge" in ids

    # Reading again does not hang or fail on the never-ending last line.
    stats = await _harvest(session, root)
    assert stats["source_errors"] == 0


def _linked(tmp_path: Path, what: str) -> tuple[Path, Path]:
    """A places folder where one part of the way to a session is a link to a
    folder or file outside: ``(places root, the file as the harvester names it)``."""
    pid = str(uuid.uuid4())
    real = tmp_path / "outside" / pid
    (real / "omp" / "cwd").mkdir(parents=True)
    (real / "omp" / "cwd" / "a.jsonl").write_text(_omp("x1") + "\n")
    root = tmp_path / "places"
    parts = {"place": Path(pid), "omp": Path(pid, "omp"), "folder": Path(pid, "omp", "cwd"), "file": Path(pid, "omp", "cwd", "a.jsonl")}
    link = root / parts[what]
    link.parent.mkdir(parents=True)
    link.symlink_to(tmp_path / "outside" / parts[what])
    return root, root / parts["file"]


@pytest.mark.parametrize("what", ["place", "omp", "folder", "file"])
async def test_the_search_itself_follows_no_link(tmp_path, what):
    root, _ = _linked(tmp_path, what)
    assert _place_omp_session_files(root) == []


@pytest.mark.parametrize("what", ["omp", "folder", "file"])
async def test_a_link_put_there_after_the_search_is_not_opened(tmp_path, what):
    """Between the search and the reading the place can swap a part of the way."""
    root, path = _linked(tmp_path, what)
    place = root / path.relative_to(root).parts[0]
    assert harvest_file(str(path)) != []  # followed, it would be read
    assert harvest_file(str(path), root=place) == []
    assert _count_lines(str(path), root=place) == 0


async def test_a_file_too_large_is_left_alone(tmp_path, monkeypatch):
    root = tmp_path / "places"
    small = _place_file(root, uuid.uuid4(), [_omp("s1")])
    _place_file(root, uuid.uuid4(), [_omp("b1")] * 9)
    monkeypatch.setattr(token_harvester, "_PLACE_FILE_MAX_BYTES", small.stat().st_size)
    assert [path for _, _, path in _place_omp_session_files(root)] == [small]


# ── hostile lines in one place must not stop the next place ──────────────


def _line(**kw):
    d = json.loads(_omp("evil"))
    for k, v in kw.items():
        if k in ("id", "timestamp", "cwd", "provider"):
            d[k] = v
            if k == "provider":
                d["message"][k] = v
        elif k in ("usage", "model", "message"):
            (d if k == "message" else d["message"])[k] = v
        else:
            d["message"]["usage"][k] = v
    return json.dumps(d)


CASES = {
    "plain": _omp("fine"), "a list": "[1]", "a number": "5", "null": "null",
    "deep": "[" * 200000, "huge digits": '{"type":' + "9" * 5000 + "}",
    "message is text": _line(message="x"), "usage is a list": _line(usage=[1]),
    "input is text": _line(input="12"), "output is a list": _line(output=[1]),
    "output inf": _line(output=float("inf")), "output too large": _line(output=2**80),
    "output over int4": _line(output=2**40), "negative": _line(output=-5),
    "bool": _line(output=True), "model is a list": _line(model=["m"]),
    "model is an object": _line(model={"a": 1}), "NUL in the model": _line(model="m\0x"),
    "lone surrogate": _line(model="m\ud800"), "id is a list": _line(id=[1]),
    "provider is an object": _line(provider={"a": 1}), "time is a number": _line(timestamp=5),
    "time far away": _line(timestamp="9999-12-31T23:59:59-14:00"),
    "header cwd is a list": '{"type":"session","cwd":[1]}\n' + _omp("c1"),
    "header is a list": '["type",{"type":"session"}]\n' + _omp("c2"),
}


@pytest.mark.parametrize("name", CASES)
async def test_the_next_place_is_counted_all_the_same(session, tmp_path, name):
    root = tmp_path / "places"
    bad, good = uuid.UUID(int=1), uuid.UUID(int=2)
    _place_file(root, bad, CASES[name] + "\n")
    _place_file(root, good, [_omp("good")])
    stats = await _harvest(session, root)
    ids = [e.message_uuid.rsplit(":", 1)[-1] for e in await _events(session)]
    assert "good" in ids and stats["source_errors"] == 0, (stats["source_errors"], ids)


async def test_a_file_error_is_isolated_logged_without_content_and_not_reread(session, tmp_path, monkeypatch, caplog):
    from app.services import token_harvester

    root = tmp_path / "places"
    bad, good = uuid.UUID(int=3), uuid.UUID(int=4)
    _place_file(root, bad, [_omp("before-bad")], name="2026-12-22T09-00-00-000Z_bad.jsonl")
    _place_file(root, good, [_omp("good-next")])
    original = token_harvester.harvest_file
    calls = []

    def flaky(path, processed_lines=0, *, root=None, **kw):
        calls.append(path)
        if "bad.jsonl" in path:
            raise RuntimeError("secret-content " + str(path))
        return original(path, processed_lines, root=root, **kw)

    monkeypatch.setattr(token_harvester, "harvest_file", flaky)
    with caplog.at_level("ERROR"):
        stats = await _harvest(session, root)
    assert stats["source_errors"] == 1
    assert caplog.records and "secret-content" not in caplog.records[-1].getMessage()
    ids = [e.message_uuid.rsplit(":", 1)[-1] for e in await _events(session)]
    assert ids == ["good-next"]
    # Unchanged bad file: the next pass does not read it in full again.
    before = len(calls)
    stats2 = await _harvest(session, root)
    assert stats2["source_errors"] == 0
    assert len(calls) == before
    assert [e.message_uuid.rsplit(":", 1)[-1] for e in await _events(session)] == ["good-next"]

    # Once the file changes, its good lines are read again and booked once.
    monkeypatch.setattr(token_harvester, "harvest_file", original)
    bad_line = _omp("before-bad")
    _place_file(root, bad, [bad_line, _omp("after-fix")], name="2026-12-22T09-00-00-000Z_bad.jsonl")
    os.utime(root / str(bad) / "omp" / "--workspace--" / "2026-12-22T09-00-00-000Z_bad.jsonl", (1, 1))
    await _harvest(session, root)
    await _harvest(session, root)
    ids = sorted(e.message_uuid.rsplit(":", 1)[-1] for e in await _events(session))
    assert ids == ["after-fix", "before-bad", "good-next"]


async def test_helper_sessions_one_level_deeper_are_counted_with_own_ids(session, tmp_path):
    root = tmp_path / "places"
    place_id = uuid.uuid4()
    parent_sid = uuid.uuid4()
    helper_sid = uuid.uuid4()
    base = _place_file(root, place_id, [_omp("same-short")], name=f"2026-12-22T09-00-00-000Z_{parent_sid}.jsonl")
    helper_dir = base.parent / str(parent_sid)
    helper_dir.mkdir()
    helper_file = helper_dir / f"2026-12-22T09-00-01-000Z_{helper_sid}.jsonl"
    helper_file.write_text(_omp("same-short") + "\n")
    # Reserved folders and links one level deeper stay out.
    for sub in (".mc", "journal", "previews"):
        d = base.parent / sub
        d.mkdir()
        (d / f"2026-12-22T09-00-02-000Z_{uuid.uuid4()}.jsonl").write_text(_omp("reserved") + "\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / f"2026-12-22T09-00-03-000Z_{uuid.uuid4()}.jsonl").write_text(_omp("linked") + "\n")
    (base.parent / "linked").symlink_to(outside, target_is_directory=True)
    deeper = helper_dir / "deeper"
    deeper.mkdir()
    (deeper / f"2026-12-22T09-00-04-000Z_{uuid.uuid4()}.jsonl").write_text(_omp("deeper") + "\n")

    await _harvest(session, root)
    rows = await _events(session)
    by_session = {e.session_id: e for e in rows}
    assert set(by_session) == {str(parent_sid), str(helper_sid)}
    assert len({e.message_uuid for e in rows}) == 2
    assert all(e.origin == "chat" and e.harness == "omp" for e in rows)
    # Second pass books nothing twice.
    stats = await _harvest(session, root)
    assert stats["new_events"] == 0
    assert len(await _events(session)) == 2


async def test_place_file_size_limit_at_search_and_at_open(session, tmp_path, monkeypatch, caplog):
    from app.services import token_harvester

    root = tmp_path / "places"
    place_id = uuid.uuid4()
    monkeypatch.setattr(token_harvester, "_PLACE_FILE_MAX_BYTES", 1024)
    big = _place_file(root, place_id, ["x" * 2048], name="2026-12-22T09-00-00-000Z_big.jsonl")
    _place_file(root, place_id, [_omp("small")], name="2026-12-22T09-00-00-000Z_small.jsonl")
    with caplog.at_level("WARNING"):
        stats = await _harvest(session, root)
    assert stats["new_events"] == 1
    assert any(str(place_id) in r.getMessage() for r in caplog.records)
    assert not any(str(big) in r.getMessage() or "big.jsonl" in r.getMessage() for r in caplog.records)
    # At open: harvest_file and _count_lines refuse a file over the cap too.
    assert token_harvester.harvest_file(str(big), root=big.parents[2]) == []
    assert token_harvester._count_lines(str(big), root=big.parents[2]) == 0
    assert [e.message_uuid.rsplit(":", 1)[-1] for e in await _events(session)] == ["small"]


async def test_a_count_that_is_null_is_zero_and_the_answer_still_counts():
    """Both parsers: a program may write ``null`` for what it did not measure."""
    omp = json.loads(_omp("n1"))
    omp["message"]["usage"]["cacheRead"] = None
    assert token_harvester.parse_transcript_line(json.dumps(omp), session_id="s")["cache_read_tokens"] == 0
    claude = {"type": "assistant", "uuid": "u1", "timestamp": TS, "sessionId": "s", "message": {
        "model": "claude-x", "usage": {"input_tokens": 3, "output_tokens": 5, "cache_read_input_tokens": None}}}
    rec = token_harvester.parse_transcript_line(json.dumps(claude))
    assert (rec["output_tokens"], rec["cache_read_tokens"], rec["cache_write_tokens"]) == (5, 0, 0)


FIRST, SECOND, THIRD = (uuid.UUID(int=n) for n in (1, 2, 3))


def _ids(rows):
    return sorted(e.message_uuid.rsplit(":", 1)[-1] for e in rows)


def _fails_once_in_the_middle(monkeypatch, place):
    real, left = token_harvester._update_harvest_state, [1]

    async def update(session, state_map, path, mtime, total):
        if str(place) in path and left:
            left.pop()
            raise OperationalError("insert", {}, Exception("the database was away for a moment"))
        return await real(session, state_map, path, mtime, total)

    monkeypatch.setattr(token_harvester, "_update_harvest_state", update)


async def _known_then_grown(session, tmp_path):
    root = tmp_path / "places"
    files = [_place_file(root, p, [_omp(f"old{n}")]) for n, p in enumerate((FIRST, SECOND, THIRD))]
    await _harvest(session, root)
    for n, f in enumerate(files):
        with f.open("a") as fh:
            fh.write(_omp(f"new{n}") + "\n")
        os.utime(f, (f.stat().st_mtime + 5,) * 2)
    return root


async def test_the_files_after_a_failed_one_are_counted_in_the_same_pass(session, tmp_path, monkeypatch):
    root = await _known_then_grown(session, tmp_path)
    _fails_once_in_the_middle(monkeypatch, FIRST)
    stats = await _harvest(session, root)
    ids = _ids(await _events(session))
    assert stats["source_errors"] == 1 and {"new1", "new2"} <= set(ids), (stats["source_errors"], ids)


async def test_a_moments_failure_does_not_lose_a_finished_chat(session, tmp_path, monkeypatch):
    root = await _known_then_grown(session, tmp_path)
    _fails_once_in_the_middle(monkeypatch, FIRST)
    await _harvest(session, root)
    session.expunge_all()
    await _harvest(session, root)  # the database is back, the files do not change any more
    ids = _ids(await _events(session))
    assert ids == ["new0", "new1", "new2", "old0", "old1", "old2"], ids


async def test_lines_written_while_a_file_fails_are_read_the_next_time(session, tmp_path, monkeypatch):
    """The mark of a broken file is the time from before the attempt."""
    root = tmp_path / "places"
    path = _place_file(root, FIRST, [_omp("a0")])
    real, left = token_harvester.harvest_file, [1]

    def read(p, *a, **kw):
        if left:
            left.pop()
            with path.open("a") as fh:
                fh.write(_omp("a1") + "\n")
            os.utime(path, (path.stat().st_mtime + 5,) * 2)
            raise ValueError("this content breaks it")
        return real(p, *a, **kw)

    monkeypatch.setattr(token_harvester, "harvest_file", read)
    assert (await _harvest(session, root))["source_errors"] == 1
    await _harvest(session, root)
    assert _ids(await _events(session)) == ["a0", "a1"]


async def test_a_database_that_was_away_before_the_booking_is_no_mark_on_the_file(session, tmp_path, monkeypatch):
    root = tmp_path / "places"
    _place_file(root, FIRST, [_omp("d0")])
    real, left = token_harvester._harvest_state, [1]

    async def state(*a, **kw):
        if left:
            left.pop()
            raise OperationalError("select", {}, Exception("the database was away for a moment"))
        return await real(*a, **kw)

    monkeypatch.setattr(token_harvester, "_harvest_state", state)
    assert (await _harvest(session, root))["source_errors"] == 1
    await _harvest(session, root)  # the file has not changed
    assert _ids(await _events(session)) == ["d0"]


async def test_a_database_connection_refused_as_oserror_is_no_mark_on_the_file(session, tmp_path, monkeypatch):
    root = tmp_path / "places"
    _place_file(root, FIRST, [_omp("d1")])
    real, left = token_harvester._harvest_state, [1]

    async def state(*a, **kw):
        if left:
            left.pop()
            raise ConnectionRefusedError(111, "connection refused")
        return await real(*a, **kw)

    monkeypatch.setattr(token_harvester, "_harvest_state", state)
    assert (await _harvest(session, root))["source_errors"] == 1
    await _harvest(session, root)  # the file has not changed
    assert _ids(await _events(session)) == ["d1"]


async def test_a_file_oserror_with_a_filename_marks_the_place_file(session, tmp_path, monkeypatch):
    root = tmp_path / "places"
    path = _place_file(root, FIRST, [_omp("f1")])
    real, left = token_harvester.harvest_file, [1]

    def read(p, processed_lines=0, **kw):
        if left:
            left.pop()
            raise PermissionError(13, "permission denied", p)
        return real(p, processed_lines, **kw)

    monkeypatch.setattr(token_harvester, "harvest_file", read)
    assert (await _harvest(session, root))["source_errors"] == 1
    await _harvest(session, root)  # the file has not changed: set aside
    assert _ids(await _events(session)) == []
    monkeypatch.setattr(token_harvester, "harvest_file", real)
    os.utime(path, (path.stat().st_mtime + 5,) * 2)
    await _harvest(session, root)
    assert _ids(await _events(session)) == ["f1"]


class _BreakingFile:
    """A readable file that raises an OSError after a few lines."""

    def __init__(self, inner, after: int):
        self.inner, self.after, self.seen = inner, after, 0

    def __iter__(self):
        return self

    def __next__(self):
        if self.seen >= self.after:
            raise OSError(5, "input/output error")
        line = next(self.inner)
        self.seen += 1
        return line

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.inner.close()


async def test_a_read_error_in_the_middle_is_read_again_from_that_line(session, tmp_path, monkeypatch):
    root = tmp_path / "places"
    _place_file(root, FIRST, [_omp("r1"), _omp("r2"), _omp("r3")])
    real, left = token_harvester._open_place_text, [2]

    def open_text(*a, **kw):
        handle = real(*a, **kw)
        if handle is not None and left[0]:
            left[0] -= 1
            if not left[0]:
                return _BreakingFile(handle, 1)
        return handle

    monkeypatch.setattr(token_harvester, "_open_place_text", open_text)
    await _harvest(session, root)
    assert _ids(await _events(session)) == ["r1"]
    await _harvest(session, root)
    rows = await _events(session)
    assert sorted(_ids(rows)) == ["r1", "r2", "r3"]
    assert sum(e.input_tokens + e.cache_read_tokens for e in rows) == 3 * 28848
    assert sum(e.output_tokens for e in rows) == 3 * 135
    first = await _numbers(session)
    await _harvest(session, root)
    assert await _numbers(session) == first


async def test_an_error_every_time_over_three_rounds_keeps_the_first_unread_line(
    session, tmp_path, monkeypatch, caplog
):
    root = tmp_path / "places"
    _place_file(root, FIRST, [_omp("r1"), _omp("r2"), _omp("r3")])
    real = token_harvester._open_place_text
    calls = []

    def open_text(*a, **kw):
        handle = real(*a, **kw)
        calls.append(1)
        if handle is not None and len(calls) % 2 == 0:
            return _BreakingFile(handle, 1)
        return handle

    monkeypatch.setattr(token_harvester, "_open_place_text", open_text)
    with caplog.at_level("WARNING", logger="mc.token_harvester"):
        for _ in range(3):
            await _harvest(session, root)
    assert _ids(await _events(session)) == ["r1"]
    assert len([r for r in caplog.records if "OS error" in r.getMessage()]) == 1
    assert (await session.exec(select(ModelUsageHarvestState))).one().processed_lines == 1
    monkeypatch.setattr(token_harvester, "_open_place_text", real)
    await _harvest(session, root)
    rows = await _events(session)
    assert sorted(_ids(rows)) == ["r1", "r2", "r3"]
    assert sum(e.input_tokens + e.cache_read_tokens for e in rows) == 3 * 28848
    assert sum(e.output_tokens for e in rows) == 3 * 135


async def test_a_finished_broken_line_in_the_middle_is_skipped_once_and_never_reread(session, tmp_path):
    root = tmp_path / "places"
    path = _place_file(root, FIRST, [_omp("first"), "{not json", _omp("last")])
    await _harvest(session, root)
    assert sorted(_ids(await _events(session))) == ["first", "last"]
    assert (await session.exec(select(ModelUsageHarvestState))).one().processed_lines == 3
    await _harvest(session, root)
    assert sorted(_ids(await _events(session))) == ["first", "last"]
    with path.open("a") as fh:
        fh.write(_omp("next") + "\n")
    os.utime(path, (path.stat().st_mtime + 5,) * 2)
    await _harvest(session, root)
    assert sorted(_ids(await _events(session))) == ["first", "last", "next"]
    assert (await session.exec(select(ModelUsageHarvestState))).one().processed_lines == 4


async def test_a_helpers_folder_that_is_a_link_is_not_entered(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "h.jsonl").write_text(_omp("h1") + "\n")
    own = _place_file(tmp_path / "places", FIRST, [_omp("o1")])
    (own.parent / "session").symlink_to(outside, target_is_directory=True)
    assert [path for _, _, path in _place_omp_session_files(tmp_path / "places")] == [own]


def _answer(rid, inp, cache, out, sec):
    return _make_omp_line(short_id=f"s{sec}", response_id=rid, input_tokens=inp, cache_read=cache,
                          output_tokens=out, timestamp=f"2026-12-22T09:00:0{sec}.000Z")


async def _correct(session, root):
    return await token_harvester.backfill_omp_token_deltas(session, agent_base_paths=[str(root.parent / "none")],
                                           places_root=str(root), heads_root=str(root.parent / "none"))


async def _numbers(session):
    session.expire_all()
    return [(e.input_tokens, e.cache_read_tokens, e.output_tokens) for e in await _events(session)]


async def test_an_answer_twice_in_one_reading_stays_as_it_was_booked(session, tmp_path):
    root = tmp_path / "places"
    _place_file(root, FIRST, [_answer("r1", 5, 7, 1, 1), _answer("r1", 50, 900, 80, 2)])
    await _harvest(session, root)
    booked = await _numbers(session)
    assert booked == [(50, 900, 80)]  # the line with the most output, not the first
    stats = await _correct(session, root)
    assert (await _numbers(session), stats["events_corrected"]) == (booked, 0)


async def test_a_claude_row_is_never_rewritten(session, tmp_path):
    root = tmp_path / "places"
    own = str(uuid.uuid4())
    session.add(ModelUsageEvent(id=uuid.uuid4(), harness="claude", model="claude-x", provider="anthropic",
                                session_id="s", message_uuid=own, input_tokens=3, output_tokens=4, cache_read_tokens=5,
                                cache_write_tokens=0, ts=datetime(2026, 12, 22, tzinfo=timezone.utc), source_file="elsewhere"))
    await session.commit()
    _place_file(root, FIRST, [json.dumps({"type": "assistant", "uuid": own, "timestamp": "2026-12-22T09:00:00Z", "message": {
        "model": "claude-x", "id": "m", "usage": {"input_tokens": 999, "output_tokens": 4, "cache_read_input_tokens": 111}}})])
    await _correct(session, root)
    assert await _numbers(session) == [(3, 5, 4)]


async def test_an_answer_that_grew_in_two_readings_keeps_the_line_that_was_booked(session, tmp_path):
    root = tmp_path / "places"
    path = _place_file(root, FIRST, [_answer("r1", 50, 900, 80, 1)])
    await _harvest(session, root)
    with path.open("a") as fh:
        fh.write(_answer("r1", 5, 7, 1, 2) + "\n")
    os.utime(path, (path.stat().st_mtime + 5,) * 2)
    await _harvest(session, root)
    before = await _numbers(session)
    assert (await _correct(session, root))["events_corrected"] == 0
    assert await _numbers(session) == before == [(50, 900, 80)]


@pytest.mark.parametrize("what", ["a line of another program", "a row of another file"])
async def test_the_correction_needs_an_omp_line_and_a_row_of_this_file(session, tmp_path, what):
    root = tmp_path / "places"
    line = _answer("r1", 50, 900, 80, 1)
    if what == "a line of another program":
        line = json.dumps({"type": "assistant", "uuid": "u1", "timestamp": "2026-12-22T09:00:01Z", "message": {
            "model": "claude-x", "id": "m", "usage": {"input_tokens": 999, "output_tokens": 80}}})
    path = _place_file(root, FIRST, [line])
    rec = harvest_file(str(path), root=root / str(FIRST))[0]
    session.add(ModelUsageEvent(
        id=uuid.uuid4(), harness="x", model=rec["model"], provider="p", session_id="s", message_uuid=rec["uuid"],
        input_tokens=1, output_tokens=80, cache_read_tokens=2, cache_write_tokens=0,
        ts=datetime(2026, 12, 22, 9, 0, 1, tzinfo=timezone.utc),
        source_file="elsewhere" if what == "a row of another file" else str(path)))
    await session.commit()
    assert (await _correct(session, root))["events_corrected"] == 0
    assert await _numbers(session) == [(1, 2, 80)]
