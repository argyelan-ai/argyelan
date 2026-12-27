"""A page of a chat's files folder, shown as a real page (routers/chat_result_view.py).

The agent of a chat with a computer of its own writes its result to
``/workspace/files``; the chat's result view shows that page in MC's
sandboxed frame from a signed folder URL. These tests hold the boundary of
``routers/deliverable_view.py`` for it: only who may see the chat, one
folder, read-only, no link followed anywhere, every answer sandboxed, and
never a step into the computer.
"""
from __future__ import annotations

import os
import time
import uuid
from urllib.parse import quote

import pytest

from app.models.chat_record import Chat
from tests.test_chat_core_read import _user
from tests.test_chat_core_write import _db
from tests.test_chat_place_send import make_rig

VIEW = "/api/v1/chat-view/"


@pytest.fixture
async def rig(tmp_path, monkeypatch, make_agent, client):
    from app.routers import chat_result_view

    chat_result_view._budgets.clear()
    chat_result_view._grants.clear()
    return await make_rig(tmp_path, monkeypatch, make_agent, client)


def _files(rig):
    root = rig.manager.folder(rig.place) / "files"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _site(rig, sub: str = "site"):
    folder = _files(rig) / sub if sub else _files(rig)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "index.html").write_text(
        '<!doctype html><title>Weather</title><link rel="stylesheet" href="style.css"><img src="chart.png">'
    )
    (folder / "style.css").write_text("body{color:green}")
    (folder / "chart.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (folder / ".env").write_text("SECRET=1")
    (_files(rig) / "secret.txt").write_text("not of this page")
    return folder


def _reason(response) -> str | None:
    try:
        return response.json().get("detail", {}).get("reason")
    except Exception:  # noqa: BLE001
        return None


async def _mint(rig, path: str, auth=None):
    return await rig.client.post(f"{rig.url}/computer/view-url", json={"path": path}, headers=auth or rig.auth)


async def _anon_get(client, url: str, **kw):
    """GET without the person's Authorization header — an iframe sends none."""
    saved = client.headers.pop("authorization", None)
    try:
        return await client.get(url, **kw)
    finally:
        if saved is not None:
            client.headers["Authorization"] = saved


def _token_of(url: str) -> str:
    return url.split(VIEW, 1)[1].split("/", 1)[0]


def _folder_of(url: str) -> str:
    return url.rsplit("/", 1)[0] + "/"


def _assert_error_headers(resp):
    csp = resp.headers.get("content-security-policy", "")
    directives = [d.strip() for d in csp.split(";")]
    assert "sandbox" in directives and "default-src 'none'" in directives, (resp.status_code, csp)
    assert "allow-scripts" not in csp
    assert resp.headers.get("x-content-type-options") == "nosniff"
    assert resp.headers.get("referrer-policy") == "no-referrer"
    assert resp.headers.get("cache-control") == "no-store"
    assert "set-cookie" not in resp.headers
    assert "access-control-allow-origin" not in resp.headers


async def _page(rig, path="site/index.html"):
    got = await _mint(rig, path)
    assert got.status_code == 200, got.text
    return got.json()["url"]


# ── the page and its files ──────────────────────────────────────────────


async def test_the_page_shows_with_its_files_in_the_sandbox_without_the_computer(rig):
    _site(rig)
    minted = await _mint(rig, "site/index.html")
    assert minted.status_code == 200, minted.text
    body = minted.json()
    assert body["expires_in"] == 600
    url = body["url"]
    assert url.startswith(VIEW) and url.endswith("/index.html")
    assert "site" not in url.split("/")  # the folder is in the signed claims, the URL holds only the page

    page = await _anon_get(rig.client, url)
    assert page.status_code == 200, page.text
    assert page.headers["content-type"].startswith("text/html")
    csp = page.headers["content-security-policy"]
    directives = [d.strip() for d in csp.split(";")]
    assert directives[0] == "sandbox allow-scripts"
    assert "allow-same-origin" not in csp
    assert "connect-src 'none'" in directives and "form-action 'none'" in directives
    assert "frame-ancestors 'self'" in directives
    assert f"/api/v1/chat-view/{_token_of(url)}/" in csp
    assert page.headers["x-content-type-options"] == "nosniff"
    assert page.headers["referrer-policy"] == "no-referrer"
    assert "set-cookie" not in page.headers
    # MC's preview guard goes right after the doctype; the page follows unchanged.
    from app.services import page_view

    assert page.content.startswith(b"<!doctype html><script>" + page_view.PREVIEW_GUARD_SCRIPT.encode())
    assert page.content.endswith(b'<img src="chart.png">')

    css = await _anon_get(rig.client, _folder_of(url) + "style.css")
    assert css.status_code == 200 and css.content == b"body{color:green}"
    assert css.headers["content-type"].startswith("text/css")
    png = await _anon_get(rig.client, _folder_of(url) + "chart.png")
    assert png.status_code == 200 and png.headers["content-type"] == "image/png"
    # Reading is disk only: nothing started, woke or entered the computer.
    assert rig.docker.calls == []


async def test_a_page_at_the_top_of_the_files_folder(rig):
    _site(rig, sub="")
    url = await _page(rig, "index.html")
    assert (await _anon_get(rig.client, url)).status_code == 200
    assert (await _anon_get(rig.client, _folder_of(url) + "secret.txt")).status_code == 200  # its own folder


async def test_a_page_with_spaces_and_accents_in_its_name(rig):
    folder = _files(rig) / "Wetter Woche"
    folder.mkdir()
    (folder / "Übersicht.html").write_text("<p>ok</p>")  # lang-de-ok: accented file name under test
    url = await _page(rig, "Wetter Woche/Übersicht.html")  # lang-de-ok: accented file name under test
    assert url.endswith("/" + quote("Übersicht.html"))  # lang-de-ok: accented file name under test
    got = await _anon_get(rig.client, url)
    assert got.status_code == 200 and got.content.endswith(b"<p>ok</p>")


async def test_the_files_beside_the_folder_stay_out(rig):
    _site(rig)
    url = await _page(rig)
    folder = _folder_of(url)
    for escape in ("%2e%2e/secret.txt", "..%2fsecret.txt", "%2E%2E%2Fsecret.txt", "%252e%252e/secret.txt",
                   "%2e/style.css", "sub/%2e%2e/style.css"):
        got = await _anon_get(rig.client, folder + escape)
        assert got.status_code in (403, 404), (escape, got.status_code)
        _assert_error_headers(got)


async def test_hidden_names_are_refused(rig):
    _site(rig)
    (_files(rig) / "site" / ".git").mkdir()
    (_files(rig) / "site" / ".git" / "config").write_text("[core]")
    url = await _page(rig)
    for name in (".env", ".git/config", "%2eenv"):
        got = await _anon_get(rig.client, _folder_of(url) + name)
        assert got.status_code == 404, (name, got.status_code)
        _assert_error_headers(got)


async def test_a_link_to_a_file_is_refused(rig, tmp_path):
    site = _site(rig)
    outside = tmp_path / "outside.txt"
    outside.write_text("host secret")
    os.symlink(outside, site / "leak.css")
    os.symlink(_files(rig) / "secret.txt", site / "inside.css")  # even one that stays in the files folder
    os.symlink(site / "style.css", site / "alias.css")  # and one that stays in the page's own folder
    url = await _page(rig)
    for name in ("leak.css", "inside.css", "alias.css"):
        got = await _anon_get(rig.client, _folder_of(url) + name)
        assert got.status_code == 403, (name, got.status_code)
        assert b"secret" not in got.content and b"green" not in got.content
        _assert_error_headers(got)


async def test_a_link_to_a_folder_is_refused(rig, tmp_path):
    site = _site(rig)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "a.css").write_text("host secret")
    os.symlink(outside, site / "assets")
    url = await _page(rig)
    got = await _anon_get(rig.client, _folder_of(url) + "assets/a.css")
    assert got.status_code == 403 and b"secret" not in got.content
    _assert_error_headers(got)


async def test_the_page_folder_swapped_for_a_link_after_minting_is_refused(rig, tmp_path):
    site = _site(rig)
    url = await _page(rig)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "style.css").write_text("host secret")
    os.rename(site, _files(rig) / "moved")
    os.symlink(elsewhere, site)
    got = await _anon_get(rig.client, _folder_of(url) + "style.css")
    assert got.status_code == 403 and b"secret" not in got.content


async def test_the_files_folder_as_a_link_is_refused(rig, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "index.html").write_text("<p>host</p>")
    files = rig.manager.folder(rig.place) / "files"
    files.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(elsewhere, files)
    got = await _mint(rig, "index.html")
    assert got.status_code == 404 and _reason(got) == "file_unknown"


async def test_a_pipe_is_not_served_and_does_not_hang(rig):
    site = _site(rig)
    os.mkfifo(site / "pipe.css")
    url = await _page(rig)
    got = await _anon_get(rig.client, _folder_of(url) + "pipe.css")
    assert got.status_code == 404
    _assert_error_headers(got)


async def test_a_folder_is_no_file(rig):
    site = _site(rig)
    (site / "img").mkdir()
    url = await _page(rig)
    got = await _anon_get(rig.client, _folder_of(url) + "img")
    assert got.status_code == 404


# ── minting: what may be asked for ──────────────────────────────────────


async def test_minting_refuses_what_is_no_page_of_the_folder(rig, tmp_path):
    site = _site(rig)
    (tmp_path / "out.html").write_text("<p>host</p>")
    os.symlink(tmp_path / "out.html", site / "linked.html")
    os.mkfifo(site / "pipe.html")
    (site / "folder.html").mkdir()
    for path in ("../out.html", "site/../../out.html", "/etc/passwd.html", "site/linked.html", "site/pipe.html",
                 "site/folder.html", "site/missing.html", ".hidden/index.html", "site/.page.html", "site//index.html",
                 "", "site/", "site\\index.html", "a\x00.html"):
        got = await _mint(rig, path)
        assert got.status_code == 404 and _reason(got) == "file_unknown", (path, got.status_code, got.text)
    for path in ("site/style.css", "site/chart.png"):
        got = await _mint(rig, path)
        assert got.status_code == 422 and _reason(got) == "bad_request", (path, got.text)
    for body in ({"path": 3}, {"path": "site/index.html", "more": 1}, {}):
        got = await rig.client.post(f"{rig.url}/computer/view-url", json=body, headers=rig.auth)
        assert got.status_code == 422 and _reason(got) == "bad_request", (body, got.text)


async def test_minting_needs_a_person(rig):
    _site(rig)
    saved = rig.client.headers.pop("authorization", None)
    try:
        got = await rig.client.post(f"{rig.url}/computer/view-url", json={"path": "site/index.html"})
    finally:
        if saved is not None:
            rig.client.headers["Authorization"] = saved
    assert got.status_code == 401


async def test_a_viewer_who_sees_the_chat_may_open_it(rig):
    _site(rig)
    _, auth = await _user("viewer")
    got = await _mint(rig, "site/index.html", auth)
    assert got.status_code == 200, got.text
    assert (await _anon_get(rig.client, got.json()["url"])).status_code == 200


async def test_another_persons_chat_is_gone(rig):
    _site(rig)
    owner, _ = await _user("viewer")
    async with _db() as s:
        chat = await s.get(Chat, rig.chat.id)
        chat.owner_user_id = owner.id
        s.add(chat)
        await s.commit()
    _, auth = await _user("viewer")
    got = await _mint(rig, "site/index.html", auth)
    assert got.status_code == 404 and _reason(got) == "chat_gone"


async def test_a_chat_without_a_computer_has_no_page(rig):
    async with _db() as s:
        chat = Chat(title="agent chat", harness="omp", runtime_id=rig.runtime.id, legacy_agent_id=rig.agent.id,
                    next_seq=1, pinned=False, agent_default=False)
        s.add(chat)
        await s.commit()
        chat_id = chat.id
    got = await rig.client.post(f"/api/v1/chat-record/chats/{chat_id}/computer/view-url",
                                json={"path": "index.html"}, headers=rig.auth)
    assert got.status_code == 409 and _reason(got) == "no_computer"


# ── the token ───────────────────────────────────────────────────────────


async def test_a_token_works_only_for_the_person_who_still_sees_the_chat(rig, monkeypatch):
    """Bound to the person: once they may no longer see the chat (here it
    gets another owner), the URL stops within the check window."""
    from app.routers import chat_result_view

    _site(rig)
    viewer, auth = await _user("viewer")
    url = (await _mint(rig, "site/index.html", auth)).json()["url"]
    assert (await _anon_get(rig.client, url)).status_code == 200
    owner, _ = await _user("viewer")
    async with _db() as s:
        chat = await s.get(Chat, rig.chat.id)
        chat.owner_user_id = owner.id
        s.add(chat)
        await s.commit()
    later = time.time() + chat_result_view.GRANT_CACHE_SECONDS + 1
    monkeypatch.setattr(chat_result_view.time, "time", lambda: later)
    got = await _anon_get(rig.client, url)
    assert got.status_code == 403
    _assert_error_headers(got)


async def test_logging_out_ends_the_view_within_the_check_window(rig, monkeypatch):
    from app.models.user import User
    from app.routers import chat_result_view

    _site(rig)
    url = await _page(rig)
    assert (await _anon_get(rig.client, url)).status_code == 200
    async with _db() as s:
        user = await s.get(User, rig.user.id)
        user.token_version += 1
        s.add(user)
        await s.commit()
    later = time.time() + chat_result_view.GRANT_CACHE_SECONDS + 1
    monkeypatch.setattr(chat_result_view.time, "time", lambda: later)
    got = await _anon_get(rig.client, url)
    assert got.status_code == 403
    _assert_error_headers(got)


async def test_a_deactivated_person_loses_the_view(rig, monkeypatch):
    from app.models.user import User
    from app.routers import chat_result_view

    _site(rig)
    url = await _page(rig)
    async with _db() as s:
        user = await s.get(User, rig.user.id)
        user.is_active = False
        s.add(user)
        await s.commit()
    chat_result_view._grants.clear()
    assert (await _anon_get(rig.client, url)).status_code == 403


async def test_an_expired_token_is_refused(rig, monkeypatch):
    from app.routers import chat_result_view

    _site(rig)
    url = await _page(rig)
    later = time.time() + chat_result_view.VIEW_TTL_SECONDS + 1
    monkeypatch.setattr(chat_result_view.time, "time", lambda: later)
    got = await _anon_get(rig.client, url)
    assert got.status_code == 403
    _assert_error_headers(got)


async def test_a_token_for_another_chat_or_place_opens_nothing_here(rig, tmp_path):
    """A signed token names its chat and place: one for a chat this person
    cannot see, or one whose place is not the chat's, is refused — even with
    MC's own signature on it."""
    from app.models.chat_place import ChatPlace
    from app.routers import chat_result_view

    _site(rig)
    viewer, _ = await _user("viewer")
    owner, _ = await _user("viewer")
    async with _db() as s:
        other_place = ChatPlace()
        s.add(other_place)
        await s.flush()
        private = Chat(title="private", harness="omp", runtime_id=rig.runtime.id, legacy_agent_id=rig.agent.id,
                       place_id=other_place.id, owner_user_id=owner.id, next_seq=1, pinned=False,
                       agent_default=False)
        s.add(private)
        await s.commit()
        private_id, other_place_id = private.id, other_place.id
    theirs = tmp_path / "places" / str(other_place_id) / "files"
    theirs.mkdir(parents=True)
    (theirs / "index.html").write_text("<p>their page</p>")

    cases = [
        # The viewer, a chat they cannot see, its own place.
        dict(user_id=viewer.id, chat_id=private_id, place_id=other_place_id),
        # The viewer, a chat they see, but another chat's place.
        dict(user_id=viewer.id, chat_id=rig.chat.id, place_id=other_place_id),
        # Nobody MC knows.
        dict(user_id=uuid.uuid4(), chat_id=rig.chat.id, place_id=rig.place),
    ]
    for case in cases:
        token = chat_result_view.mint_view_token(token_version=0, folder="", **case)
        got = await _anon_get(rig.client, f"{VIEW}{token}/index.html")
        assert got.status_code == 403, case
        assert b"their page" not in got.content
        _assert_error_headers(got)


async def test_a_deliverable_token_opens_no_chat_folder_and_the_other_way_round(rig):
    from app.routers import chat_result_view, deliverable_view

    _site(rig)
    dv = deliverable_view.mint_view_token(user_id=rig.user.id, token_version=0, task_id=uuid.uuid4(),
                                          deliverable_id=uuid.uuid4(), folder="site")
    got = await _anon_get(rig.client, f"{VIEW}{dv}/index.html")
    assert got.status_code == 403
    cv = chat_result_view.mint_view_token(user_id=rig.user.id, token_version=0, chat_id=rig.chat.id,
                                          place_id=rig.place, folder="site")
    assert (await _anon_get(rig.client, f"{VIEW}{cv}/index.html")).status_code == 200
    got = await _anon_get(rig.client, f"/api/v1/deliverable-view/{cv}/index.html")
    assert got.status_code == 403


async def test_a_tampered_or_garbage_token_is_refused(rig):
    from app.routers import chat_result_view

    _site(rig)
    url = await _page(rig)
    token = _token_of(url)
    prefix, body, sig = token.split(".")
    flipped = sig[:-1] + ("A" if sig[-1] != "A" else "B")
    for bad in (f"{prefix}.{body}.{flipped}", "garbage", "cv1.e30.x", "dv1." + body + "." + sig):
        got = await _anon_get(rig.client, f"{VIEW}{bad}/index.html")
        assert got.status_code == 403, bad
        _assert_error_headers(got)
    assert "garbage" not in chat_result_view._budgets


async def test_a_page_has_a_request_budget(rig, monkeypatch):
    from app.routers import chat_result_view

    _site(rig)
    monkeypatch.setattr(chat_result_view, "VIEW_MAX_REQUESTS", 3)
    url = await _page(rig)
    for _ in range(3):
        assert (await _anon_get(rig.client, _folder_of(url) + "style.css")).status_code == 200
    got = await _anon_get(rig.client, _folder_of(url) + "style.css")
    assert got.status_code == 429
    _assert_error_headers(got)


# ── methods and paths ───────────────────────────────────────────────────


async def test_only_get_and_every_error_is_sandboxed(rig):
    _site(rig)
    url = await _page(rig)
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        saved = rig.client.headers.pop("authorization", None)
        try:
            got = await rig.client.request(method, url)
        finally:
            if saved is not None:
                rig.client.headers["Authorization"] = saved
        assert got.status_code == 405, (method, got.status_code)
        assert got.headers.get("allow") == "GET"
        _assert_error_headers(got)
    for path in ("/api/v1/chat-view", "/api/v1/chat-view/", f"/api/v1/chat-view/{_token_of(url)}"):
        got = await _anon_get(rig.client, path)
        assert got.status_code == 404, path
        _assert_error_headers(got)
    missing = await _anon_get(rig.client, _folder_of(url) + "nope.css")
    assert missing.status_code == 404
    _assert_error_headers(missing)


async def test_a_range_of_a_file(rig):
    site = _site(rig)
    (site / "clip.bin").write_bytes(bytes(range(100)))
    url = await _page(rig)
    got = await _anon_get(rig.client, _folder_of(url) + "clip.bin", headers={"Range": "bytes=10-19"})
    assert got.status_code == 206 and got.content == bytes(range(10, 20))
    assert got.headers["content-range"] == "bytes 10-19/100"


async def test_the_token_never_reaches_the_log(rig):
    from app.log_redaction import redact_secrets

    _site(rig)
    url = await _page(rig)
    token = _token_of(url)
    line = f'"GET {url} HTTP/1.1" 200'
    out = redact_secrets(line)
    assert token not in out and token.split(".")[2] not in out
    assert "/api/v1/chat-view/<REDACTED>/index.html" in out
    assert token not in redact_secrets("next=" + quote(url, safe=""))


async def test_a_page_deep_down_in_folders_with_umlauts_opens(rig):
    folder = "/".join(["\u00fc" * 60] * 5)
    _site(rig, folder)
    minted = await _mint(rig, f"{folder}/index.html")
    assert minted.status_code == 200, minted.text
    shown = await _anon_get(rig.client, minted.json()["url"])
    assert shown.status_code == 200 and "Weather" in shown.text
