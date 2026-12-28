"""The token harvester reads the omp sessions of chats with their own place.

A place's folders are hostile (ADR-121 §7): only omp's own session files
directly in ``places/<id>/omp/<cwd>/`` are read, never a link, never ``.mc/``,
``journal/``, ``previews/`` or ``work/``. Rows are Argyelan's own (``origin``
chat), booked on the chat's agent when it has one and always ``harness=omp``.
An orphan place (its chat is gone) still counts as a chat.
"""
from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from sqlmodel import select

from app.models.agent import Agent
from app.models.chat_place import ChatPlace
from app.models.chat_record import Chat
from app.models.model_usage import ModelUsageEvent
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

    # Files in subfolders (MC's copy/journal/previews) are not omp's own.
    for sub in (".mc", "journal", "previews", "deeper"):
        d = folder / sub
        d.mkdir(parents=True, exist_ok=True)
        (d / "2026-12-22T09-00-00-000Z_x.jsonl").write_text(
            _omp(f"sub-{sub}") + "\n")
    # Not directly under omp/: a file at omp/ level and deeper than one folder.
    (folder.parent / "2026-12-22T09-00-00-000Z_root.jsonl").write_text(
        _omp("root") + "\n")
    deeper = folder.parent / "sub" / "deep"
    deeper.mkdir(parents=True)
    (deeper / "2026-12-22T09-00-00-000Z_deep.jsonl").write_text(
        _omp("deep") + "\n")
    # The user's project may contain any .jsonl and is never scanned.
    work = root / str(place_id) / "work" / "folder"
    work.mkdir(parents=True)
    (work / "2026-12-22T09-00-00-000Z_work.jsonl").write_text(
        _omp("work") + "\n")

    await _harvest(session, root)
    ids = [e.message_uuid.rsplit(":", 1)[-1] for e in await _events(session)]
    assert ids == ["own"]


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
