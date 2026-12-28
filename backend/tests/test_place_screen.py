"""The screen channel of a chat's own computer (bauplan B3, interface B).

One ``docker exec -i <place> place-screen`` per watched place, shared by all
of its watchers. Everything the helper writes is hostile: kind, length,
JSON fields and the start of a JPEG are checked, and the channel closes on
the first thing that is wrong. A slow watcher gets the newest picture, never
a queue. Here the helper is a fake process the test feeds byte by byte, and
once a real child process that speaks interface B.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import textwrap
import uuid
from dataclasses import dataclass

import pytest

from app.services import place_screen
from app.services.place_screen import Look, ScreenHub

JPEG = b"\xff\xd8\xff\xe0" + b"picture" * 10
WAIT = 3.0


# ── the fake helper ─────────────────────────────────────────────────────


class FakeStdin:
    def __init__(self, helper: "FakeHelper") -> None:
        self.helper, self.written, self.closed = helper, [], False

    def write(self, data: bytes) -> None:
        self.written.append(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        # A helper that keeps to interface B ends when its stdin ends.
        self.closed = True
        if not self.helper.stubborn:
            self.helper.die(0)

    def is_closing(self) -> bool:
        return self.closed


class FakeHelper:
    _pids = iter(range(50_000, 60_000))

    def __init__(self, stubborn: bool = False) -> None:
        self.stdout = asyncio.StreamReader()
        self.stdin = FakeStdin(self)
        self.returncode: int | None = None
        self.killed = False
        self.stubborn = stubborn
        self.pid = next(self._pids)
        self._done = asyncio.Event()

    def raw(self, data: bytes) -> None:
        self.stdout.feed_data(data)

    def say(self, kind: bytes, payload: bytes) -> None:
        self.raw(kind + len(payload).to_bytes(4, "big") + payload)

    def picture(self, body: bytes = JPEG) -> None:
        self.say(b"F", body)

    def json(self, obj) -> None:
        self.say(b"J", json.dumps(obj).encode())

    def state(self, screen: str = "live", **more) -> None:
        self.json({"type": "state", "screen": screen, "width": 1280, "height": 800,
                   "page": {"url": "https://example.org/", "title": "Example"}, **more})

    def die(self, code: int = 1) -> None:
        if self.returncode is None:
            self.returncode = code
            self.stdout.feed_eof()
            self._done.set()

    def kill(self) -> None:
        self.killed = True
        self.die(-9)

    def terminate(self) -> None:
        self.kill()

    async def wait(self) -> int:
        await self._done.wait()
        return self.returncode


class Spawner:
    def __init__(self) -> None:
        self.helpers: list[FakeHelper] = []
        self.names: list[str] = []
        self.stubborn = False
        self._changed = asyncio.Condition()

    async def __call__(self, name: str) -> FakeHelper:
        helper = FakeHelper(self.stubborn)
        async with self._changed:
            self.helpers.append(helper)
            self.names.append(name)
            self._changed.notify_all()
        return helper

    async def nth(self, n: int) -> FakeHelper:
        """The ``n``-th helper (0 first), once it was started."""
        async with self._changed:
            await asyncio.wait_for(self._changed.wait_for(lambda: len(self.helpers) > n), WAIT)
        return self.helpers[n]

    def alive(self) -> list[FakeHelper]:
        return [h for h in self.helpers if h.returncode is None]


@dataclass
class Places:
    looks: dict
    kept: list

    async def look(self, place_id):
        return self.looks.get(place_id, Look(None))

    async def keep(self, place_id):
        self.kept.append(place_id)


@pytest.fixture
def rig():
    spawner = Spawner()
    found = Places(looks={}, kept=[])
    hub = ScreenHub(spawn=spawner, look=found.look, keep=found.keep, name=lambda p: f"place-{p}",
                    keep_s=0.02, retry_s=(0.01,), end_wait_s=0.05)
    place = uuid.uuid4()
    found.looks[place] = Look("on", None)
    r = type("Rig", (), {})()
    r.spawner, r.places, r.hub, r.place = spawner, found, hub, place
    yield r


async def _next(watcher, *, skip_states: bool = False):
    while True:
        item = await asyncio.wait_for(watcher.next(), WAIT)
        if skip_states and isinstance(item, dict) and item.get("type") == "state":
            continue
        return item


async def _state(watcher, screen: str) -> dict:
    """The next state with this ``screen``; pictures on the way are seen."""
    while True:
        item = await asyncio.wait_for(watcher.next(), WAIT)
        if isinstance(item, bytes):
            watcher.seen(int.from_bytes(item[:4], "big"))
            continue
        if item.get("type") == "state" and item["screen"] == screen:
            return item


async def _picture(watcher) -> tuple[int, bytes]:
    item = await _next(watcher, skip_states=True)
    assert isinstance(item, bytes), item
    return int.from_bytes(item[:4], "big"), item[4:]


async def _nothing_for(watcher, seconds: float = 0.1):
    try:
        item = await asyncio.wait_for(watcher.next(), seconds)
    except asyncio.TimeoutError:
        return
    raise AssertionError(f"got {item!r}")


# ── sharing ─────────────────────────────────────────────────────────────


async def test_two_watchers_share_one_exec(rig):
    async with rig.hub.watching(rig.place) as one, rig.hub.watching(rig.place) as two:
        helper = await rig.spawner.nth(0)
        helper.state()
        helper.picture()
        for w in (one, two):
            n, body = await _picture(w)
            assert body == JPEG and n >= 1
        assert len(rig.spawner.helpers) == 1
        assert rig.spawner.names == [f"place-{rig.place}"]


async def test_a_watcher_who_comes_later_gets_the_last_picture_at_once(rig):
    async with rig.hub.watching(rig.place) as one:
        helper = await rig.spawner.nth(0)
        helper.state()
        helper.picture()
        await _picture(one)
        async with rig.hub.watching(rig.place) as two:
            first = await _next(two)
            assert first["type"] == "state" and first["screen"] == "live"
            assert (await _picture(two))[1] == JPEG


async def test_the_exec_ends_when_the_last_watcher_leaves(rig):
    async with rig.hub.watching(rig.place):
        async with rig.hub.watching(rig.place):
            helper = await rig.spawner.nth(0)
        assert helper.returncode is None, "one watcher is still there"
        assert rig.hub.running(rig.place)
    assert helper.returncode is not None
    assert helper.stdin.closed and helper.stdin.written == []
    assert not rig.hub.running(rig.place)
    assert rig.spawner.alive() == []


async def test_a_helper_that_ignores_its_end_is_killed(rig):
    rig.spawner.stubborn = True
    async with rig.hub.watching(rig.place):
        helper = await rig.spawner.nth(0)
    assert helper.killed and helper.returncode is not None


async def test_a_watcher_after_the_last_one_left_gets_a_new_exec(rig):
    async with rig.hub.watching(rig.place):
        first = await rig.spawner.nth(0)
    async with rig.hub.watching(rig.place):
        second = await rig.spawner.nth(1)
        assert second is not first and second.returncode is None


# ── a slow watcher ──────────────────────────────────────────────────────


async def test_a_slow_watcher_gets_the_newest_picture_never_a_queue(rig):
    async with rig.hub.watching(rig.place) as slow, rig.hub.watching(rig.place) as fast:
        helper = await rig.spawner.nth(0)
        helper.state()
        helper.picture(JPEG + b"1")
        n_slow, _ = await _picture(slow)
        n_fast, _ = await _picture(fast)
        fast.seen(n_fast)
        for i in (2, 3, 4):
            helper.picture(JPEG + str(i).encode())
            n_fast, body = await _picture(fast)
            assert body.endswith(str(i).encode())
            fast.seen(n_fast)
        await _nothing_for(slow)  # nothing before its "seen"
        slow.seen(n_slow + 100)  # a number it was never sent changes nothing
        await _nothing_for(slow)
        slow.seen(n_slow)
        n, body = await _picture(slow)
        assert body.endswith(b"4") and n == n_fast
        await _nothing_for(slow)


# ── hostile output ──────────────────────────────────────────────────────


@pytest.fixture(params=["torn", "too_large", "bad_kind", "bad_json", "bad_fields", "bad_picture", "empty"])
def broken(request):
    """One way the helper's output is wrong, and the code the watcher hears."""
    def torn(h):
        h.raw(b"F" + (100).to_bytes(4, "big") + JPEG[:10])
        h.die(0)

    def too_large(h):
        h.raw(b"F" + (4 * 1024 * 1024 + 1).to_bytes(4, "big"))

    def bad_kind(h):
        h.say(b"X", b"{}")

    def bad_json(h):
        h.say(b"J", b"{not json")

    def bad_fields(h):
        h.json({"type": "state", "screen": "exploded"})

    def bad_picture(h):
        h.say(b"F", b"<html>not a picture</html>")

    def empty(h):
        h.say(b"F", b"")

    cases = {"torn": (torn, "torn"), "too_large": (too_large, "too_large"), "bad_kind": (bad_kind, "bad_kind"),
             "bad_json": (bad_json, "bad_json"), "bad_fields": (bad_fields, "bad_fields"),
             "bad_picture": (bad_picture, "bad_picture"), "empty": (empty, "bad_picture")}
    return cases[request.param]


async def test_broken_output_closes_the_channel_and_nothing_of_it_passes(rig, broken):
    feed, code = broken
    async with rig.hub.watching(rig.place) as w:
        helper = await rig.spawner.nth(0)
        helper.state()
        helper.picture()
        n, _ = await _picture(w)
        w.seen(n)
        feed(helper)
        failed = await _state(w, "failed")
        assert failed["reason"] == code and failed["page"] is None
        assert helper.returncode is not None, "the channel is closed, the helper ended"
        # It comes back with a new helper; nothing of the broken output arrived.
        again = await rig.spawner.nth(1)
        again.state()
        again.picture(JPEG + b"new")
        assert (await _picture(w))[1] == JPEG + b"new"


async def test_an_oversized_frame_is_not_read_into_memory(rig):
    async with rig.hub.watching(rig.place) as w:
        helper = await rig.spawner.nth(0)
        helper.raw(b"F" + (4 * 1024 * 1024 + 1).to_bytes(4, "big"))
        assert (await _state(w, "failed"))["reason"] == "too_large"
        # It did not wait for the 4 MiB that were announced.
        assert helper.returncode is not None


async def test_a_frame_at_the_limit_passes(rig):
    big = JPEG + b"\0" * (place_screen.MAX_FRAME - len(JPEG))
    async with rig.hub.watching(rig.place) as w:
        helper = await rig.spawner.nth(0)
        helper.picture(big)
        assert (await _picture(w))[1] == big


async def test_url_and_title_are_cut_and_passed_as_plain_text(rig):
    long_url = "https://example.org/" + "a" * 5000
    title = "Hello\x1b[31m‮\x00 World" + "t" * 1000
    async with rig.hub.watching(rig.place) as w:
        helper = await rig.spawner.nth(0)
        helper.json({"type": "state", "screen": "live", "width": 1280, "height": 800,
                     "page": {"url": long_url, "title": title}, "extra": "<script>"})
        got = await _state(w, "live")
        assert len(got["page"]["url"]) == place_screen.URL_CHARS
        assert len(got["page"]["title"]) == place_screen.TITLE_CHARS
        assert got["page"]["title"].startswith("Hello[31m World")
        assert "extra" not in got and set(got) == {"type", "screen", "reason", "width", "height", "page", "control"}
        assert got["control"] == "agent"


@pytest.fixture(params=[
    {"type": "state", "screen": "live", "width": "1280", "height": 800},
    {"type": "state", "screen": "live", "width": 0, "height": 800},
    {"type": "state", "screen": "live", "width": True, "height": 800},
    {"type": "state", "screen": "live", "page": {"url": 7, "title": "x"}},
    {"type": "state", "screen": "failed", "reason": "Not A Code <b>"},
    {"type": "state", "screen": "asleep", "reason": "no_page"},
    {"type": "pointer", "x": 1.5, "y": 0.5, "click": False},
    {"type": "pointer", "x": float("nan"), "y": 0.5, "click": False},
    {"type": "pointer", "x": 0.5, "y": 0.5, "click": "yes"},
    {"type": "control", "control": "you"},
    ["state"],
])
def bad_message(request):
    return request.param


async def test_a_message_with_wrong_fields_closes_the_channel(rig, bad_message):
    async with rig.hub.watching(rig.place) as w:
        helper = await rig.spawner.nth(0)
        helper.say(b"J", json.dumps(bad_message).encode())
        assert (await _state(w, "failed"))["reason"] == "bad_fields"


async def test_a_pointer_passes_with_its_own_fields_only(rig):
    async with rig.hub.watching(rig.place) as w:
        helper = await rig.spawner.nth(0)
        helper.json({"type": "pointer", "x": 0.25, "y": 1, "click": True, "secret": "x"})
        while True:
            item = await _next(w)
            if isinstance(item, dict) and item["type"] == "pointer":
                break
        assert item == {"type": "pointer", "x": 0.25, "y": 1.0, "click": True}


async def test_nothing_the_place_says_goes_into_the_logs(rig, caplog):
    caplog.set_level(logging.DEBUG)
    async with rig.hub.watching(rig.place) as w:
        helper = await rig.spawner.nth(0)
        helper.json({"type": "state", "screen": "live", "width": 1, "height": 1,
                     "page": {"url": "https://secret.example/path", "title": "Secret title"}})
        helper.picture(JPEG + b"SECRETPICTURE")
        await _picture(w)
        helper.say(b"J", b'{"type": "state", "screen": "SECRETWORD"}')
        await _state(w, "failed")
    text = caplog.text
    for secret in ("secret.example", "Secret title", "SECRETPICTURE", "SECRETWORD"):
        assert secret not in text


# ── the helper ends ─────────────────────────────────────────────────────


async def test_a_helper_that_dies_comes_back_and_numbers_go_on(rig):
    async with rig.hub.watching(rig.place) as w:
        helper = await rig.spawner.nth(0)
        helper.state()
        helper.picture()
        n1, _ = await _picture(w)
        w.seen(n1)
        helper.die(1)
        assert (await _state(w, "failed"))["reason"] == "ended"
        again = await rig.spawner.nth(1)
        assert (await _state(w, "starting"))["reason"] is None
        again.state()
        again.picture(JPEG + b"back")
        n2, body = await _picture(w)
        assert body == JPEG + b"back" and n2 > n1
        assert rig.spawner.alive() == [again]


async def test_no_keeper_keeps_its_reason_and_the_wait_between_tries_grows(rig, monkeypatch):
    delays: list[float] = []
    gates: list[asyncio.Event] = []
    real_sleep = asyncio.sleep

    class Proxy:
        def __getattr__(self, name):
            return getattr(asyncio, name)

        async def sleep(self, delay):
            delays.append(delay)
            gates.append(asyncio.Event())
            await gates[-1].wait()

    monkeypatch.setattr(place_screen, "asyncio", Proxy())
    rig.hub._retry_s = (0.01, 0.05, 0.2)
    async with rig.hub.watching(rig.place) as w:
        for n in range(3):
            helper = await rig.spawner.nth(n)
            helper.json({"type": "state", "screen": "failed", "reason": "no_keeper"})
            helper.die(3)
            while len(delays) < n + 1:
                await real_sleep(0.001)
            got = await _state(w, "failed")
            assert got["reason"] == "no_keeper"
            gates[n].set()
    assert delays[:3] == [0.01, 0.05, 0.2]


async def test_a_helper_that_cannot_be_started_is_tried_again(rig):
    calls = []

    async def failing(name):
        calls.append(name)
        if len(calls) == 1:
            raise OSError("no docker")
        return await rig.spawner(name)

    rig.hub._spawn = failing
    async with rig.hub.watching(rig.place) as w:
        assert (await _state(w, "failed"))["reason"] == "cannot_start"
        helper = await rig.spawner.nth(0)
        helper.state()
        assert (await _state(w, "live"))["reason"] is None


# ── the place ───────────────────────────────────────────────────────────


async def test_watching_a_place_that_is_off_starts_nothing(rig):
    rig.places.looks[rig.place] = Look("off", None)
    async with rig.hub.watching(rig.place) as w:
        got = await _next(w)
        assert got["screen"] == "off" and got["reason"] == "computer_off"
        await asyncio.sleep(0.1)
    assert rig.spawner.helpers == [] and rig.places.kept == []


@pytest.fixture(params=["off", "paused", "failed", "gone"])
def stopped(request):
    return request.param


async def test_a_place_that_stops_while_watched_ends_the_exec(rig, stopped):
    async with rig.hub.watching(rig.place) as w:
        helper = await rig.spawner.nth(0)
        helper.state()
        await _state(w, "live")
        assert rig.places.kept, "watching an on place keeps it awake"
        rig.places.looks[rig.place] = Look(None if stopped == "gone" else stopped, None)
        assert (await _state(w, "off"))["reason"] == "computer_off"  # said before the helper's end
        kept = len(rig.places.kept)
        await asyncio.sleep(0.1)
        assert helper.returncode is not None
        assert len(rig.spawner.helpers) == 1, "nothing starts again while it is off"
        assert len(rig.places.kept) == kept, "an off place is not kept awake"
        # It comes on again (a message started it): the picture comes back.
        rig.places.looks[rig.place] = Look("on", None)
        again = await rig.spawner.nth(1)
        again.state()
        assert (await _state(w, "live"))["reason"] is None


async def test_a_renewed_place_gets_a_new_exec(rig):
    async with rig.hub.watching(rig.place) as w:
        helper = await rig.spawner.nth(0)
        helper.state()
        await _state(w, "live")
        rig.places.looks[rig.place] = Look("on", "renewed-now")
        again = await rig.spawner.nth(1)
        assert helper.returncode is not None and again.returncode is None


async def test_a_starting_place_says_starting_and_waits(rig):
    rig.places.looks[rig.place] = Look("starting", None)
    async with rig.hub.watching(rig.place) as w:
        got = await _next(w)
        assert got["screen"] == "starting" and got["reason"] == "computer_starting"
        await asyncio.sleep(0.1)
        assert rig.spawner.helpers == []
        rig.places.looks[rig.place] = Look("on", None)
        await rig.spawner.nth(0)


async def test_places_switched_off_say_so(rig):
    rig.places.looks[rig.place] = Look("disabled", None)
    async with rig.hub.watching(rig.place) as w:
        got = await _next(w)
        assert got["screen"] == "off" and got["reason"] == "places_disabled"


# ── shutdown ────────────────────────────────────────────────────────────


async def test_shutdown_ends_every_exec_and_every_watcher(rig):
    other = uuid.uuid4()
    rig.places.looks[other] = Look("on", None)
    async with rig.hub.watching(rig.place) as one, rig.hub.watching(other) as two:
        await rig.spawner.nth(1)
        await rig.hub.shutdown()
        assert rig.spawner.alive() == []
        for w in (one, two):
            while await asyncio.wait_for(w.next(), WAIT) is not None:
                pass
    async with rig.hub.watching(rig.place) as late:
        assert await asyncio.wait_for(late.next(), WAIT) is None
    assert len(rig.spawner.helpers) == 2


# ── a real child process ───────────────────────────────────────────────

_HELPER = textwrap.dedent(r"""
    import json, os, struct, sys, threading
    out = sys.stdout.buffer
    def say(kind, payload):
        out.write(kind + struct.pack(">I", len(payload)) + payload)
        out.flush()
    say(b"J", json.dumps({"type": "state", "screen": "live", "width": 640, "height": 400,
                          "page": {"url": "about:blank", "title": "blank"}}).encode())
    say(b"F", b"\xff\xd8\xff\xe0" + str(os.getpid()).encode())
    sys.stderr.write("helper: sent one picture\n")
    sys.stdin.buffer.read()  # until MC closes the channel
""")


async def test_a_real_child_process_speaks_interface_b_and_leaves_nothing_behind(tmp_path):
    script = tmp_path / "helper.py"
    script.write_text(_HELPER)
    procs = []

    async def spawn(name):
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-I", str(script), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        procs.append(proc)
        return proc

    place = uuid.uuid4()

    async def look(_):
        return Look("on", None)

    async def keep(_):
        return None

    hub = ScreenHub(spawn=spawn, look=look, keep=keep, name=str, keep_s=0.05, retry_s=(0.05,), end_wait_s=2.0)
    async with hub.watching(place) as w:
        live = await _state(w, "live")
        assert live["width"] == 640 and live["page"] == {"url": "about:blank", "title": "blank"}
        _, body = await _picture(w)
        assert body == b"\xff\xd8\xff\xe0" + str(procs[0].pid).encode()
        await hub.shutdown()
    assert len(procs) == 1 and procs[0].returncode is not None
    with pytest.raises(ProcessLookupError):
        os.kill(procs[0].pid, 0)


def test_the_backend_ends_the_screens_when_it_stops():
    """The lifespan's shutdown calls :func:`place_screen.shutdown` (a full
    lifespan needs PostgreSQL; what the call does is proven above)."""
    import inspect

    from app import main

    after_yield = inspect.getsource(main.lifespan).split("    yield\n", 1)[1]
    assert "_place_screen.shutdown()" in after_yield


async def test_the_process_hub_ends_through_shutdown(monkeypatch):
    spawner = Spawner()

    async def look(_):
        return Look("on", None)

    async def keep(_):
        return None

    monkeypatch.setattr(place_screen, "_hub", ScreenHub(spawn=spawner, look=look, keep=keep, name=str,
                                                        keep_s=0.02, retry_s=(0.01,), end_wait_s=0.05))
    async with place_screen.hub().watching(uuid.uuid4()):
        helper = await spawner.nth(0)
        await place_screen.shutdown()
    assert helper.returncode is not None


# ── an old picture never outlives its run ───────────────────────────────


async def test_who_joins_after_the_place_went_off_gets_no_old_picture(rig, stopped):
    async with rig.hub.watching(rig.place) as one:
        helper = await rig.spawner.nth(0)
        helper.state()
        helper.picture()
        await _picture(one)
        rig.places.looks[rig.place] = Look(None if stopped == "gone" else stopped, None)
        await _state(one, "off")
        async with rig.hub.watching(rig.place) as late:
            assert (await _next(late))["screen"] == "off"
            await _nothing_for(late)


async def test_a_waiting_picture_does_not_go_out_after_off(rig):
    async with rig.hub.watching(rig.place) as w:
        helper = await rig.spawner.nth(0)
        helper.picture(JPEG + b"1")
        n, _ = await _picture(w)
        helper.picture(JPEG + b"2")  # waits for the "seen"
        await asyncio.sleep(0.05)
        rig.places.looks[rig.place] = Look("off", None)
        await _state(w, "off")
        w.seen(n)
        await _nothing_for(w)


async def test_a_waiting_pointer_does_not_go_out_after_off(rig):
    async with rig.hub.watching(rig.place) as w:
        helper = await rig.spawner.nth(0)
        helper.state()
        await _state(w, "live")
        helper.json({"type": "pointer", "x": 0.5, "y": 0.5, "click": False})
        while w._pointer is None:
            await asyncio.wait_for(asyncio.sleep(0.005), WAIT)
        rig.places.looks[rig.place] = Look("off", None)
        while w._state is None:
            await asyncio.wait_for(asyncio.sleep(0.005), WAIT)
        assert (await _next(w))["screen"] == "off"
        await _nothing_for(w)


async def test_who_joins_after_a_renewal_gets_no_picture_of_the_old_container(rig):
    async with rig.hub.watching(rig.place) as one:
        helper = await rig.spawner.nth(0)
        helper.picture()
        n, _ = await _picture(one)
        one.seen(n)
        rig.places.looks[rig.place] = Look("on", "renewed-now")
        await rig.spawner.nth(1)
        async with rig.hub.watching(rig.place) as late:
            assert (await _next(late))["screen"] == "starting"
            await _nothing_for(late)
        await _nothing_for(one)


async def test_a_helper_that_comes_back_in_the_same_container_keeps_the_picture(rig):
    async with rig.hub.watching(rig.place) as one:
        helper = await rig.spawner.nth(0)
        helper.picture()
        await _picture(one)
        helper.die(1)
        await rig.spawner.nth(1)
        async with rig.hub.watching(rig.place) as late:
            assert (await _picture(late))[1] == JPEG


async def test_who_joins_while_a_stopped_place_still_ends_gets_no_old_picture(rig):
    rig.spawner.stubborn = True
    rig.hub._end_wait_s = 1.0
    async with rig.hub.watching(rig.place) as first:
        helper = await rig.spawner.nth(0)
        helper.state()
        helper.picture()
        await _picture(first)
        rig.places.looks[rig.place] = Look("off", None)
        while not helper.stdin.closed:  # bounded by the wait below
            await asyncio.wait_for(asyncio.sleep(0.005), WAIT)
        async with rig.hub.watching(rig.place) as late:  # the old helper is still ending
            seen = []
            while not seen or seen[-1].get("screen") != "off":
                item = await _next(late)
                assert not isinstance(item, bytes), "a picture of a computer that is off"
                seen.append(item)
            assert [i["screen"] for i in seen] == ["off"]


async def test_a_pipe_that_breaks_closes_the_channel_and_it_comes_back(rig):
    async with rig.hub.watching(rig.place) as watcher:
        helper = await rig.spawner.nth(0)
        helper.stdout.set_exception(ConnectionResetError("gone"))
        assert (await _state(watcher, "failed"))["reason"] == "torn"
        (await rig.spawner.nth(1)).state()
        await _state(watcher, "live")


async def test_a_channel_that_failed_inside_still_ends_its_helper_and_its_watchers(rig, monkeypatch):
    async def broken(self, proc):
        raise RuntimeError("a fault of ours")

    monkeypatch.setattr(place_screen._Channel, "_read", broken)
    async with rig.hub.watching(rig.place) as watcher:
        await rig.spawner.nth(0)
        assert (await _state(watcher, "failed"))["reason"] == "internal"
        await rig.hub.shutdown()
        while await _next(watcher) is not None:
            pass
    assert rig.spawner.alive() == []


# ── leaving never blocks the others ─────────────────────────────────────


async def test_a_slow_end_does_not_hold_up_other_screens(rig):
    rig.spawner.stubborn = True
    rig.hub._end_wait_s = 1.0
    other = uuid.uuid4()
    rig.places.looks[other] = Look("on", None)
    entered = asyncio.Event()

    async def watch_and_leave():
        async with rig.hub.watching(rig.place):
            entered.set()
            await rig.spawner.nth(0)

    leaving = asyncio.create_task(watch_and_leave())
    await asyncio.wait_for(entered.wait(), WAIT)
    first = await rig.spawner.nth(0)
    await asyncio.sleep(0.05)  # its end now waits for the stubborn helper
    assert not leaving.done()
    loop = asyncio.get_running_loop()
    began = loop.time()
    async with rig.hub.watching(other):
        async with rig.hub.watching(rig.place):  # the same place: a new channel
            assert loop.time() - began < 0.5
            assert (await rig.spawner.nth(2)) is not first
    await asyncio.wait_for(leaving, WAIT)
    assert first.killed


def test_the_hidden_characters_are_written_as_escapes():
    source = open(place_screen.__file__, encoding="utf-8").read()
    invisible = [c for c in source if c in "\u200e\u200f" or "\u202a" <= c <= "\u202e" or "\u2066" <= c <= "\u2069"
                 or (c < " " and c not in "\n") or "\x7f" <= c <= "\x9f"]
    assert invisible == []
    for char in "‎‮⁦⁩\x1b\x85":
        assert place_screen._HIDDEN.search("a" + char + "b")


# ── ADR-122: the helper's user, and a computer from before the screen ──


async def test_the_helper_runs_as_the_screens_own_user(monkeypatch):
    from app.services import docker_gateway

    seen = []

    async def create_subprocess(args, **kw):
        seen.append(args)
        return "proc"

    monkeypatch.setattr(docker_gateway, "create_subprocess", create_subprocess)
    assert await place_screen.gateway_spawn("mc-place-x") == "proc"
    assert seen == [["exec", "-i", "-u", "screen", "mc-place-x", "place-screen"]]


@pytest.fixture(params=[1, 126, 127], ids=["no_user", "cannot_run", "no_helper"])
def not_in_image(request):
    """How ``docker exec`` ends when the image has no screen yet."""
    return request.param


async def test_an_old_computer_says_it_needs_renewal_and_is_not_asked_again(rig, not_in_image):
    async with rig.hub.watching(rig.place) as w:
        helper = await rig.spawner.nth(0)
        helper.die(not_in_image)  # ends without a word
        assert (await _state(w, "failed"))["reason"] == "needs_renewal"
        await asyncio.sleep(0.2)
        assert len(rig.spawner.helpers) == 1, "no exec again into the same old container"
        # It was made new (its next start): the screen comes.
        rig.places.looks[rig.place] = Look("on", "renewed-now")
        again = await rig.spawner.nth(1)
        again.state()
        assert (await _state(w, "live"))["reason"] is None


async def test_a_helper_that_spoke_and_ended_is_not_an_old_computer(rig):
    async with rig.hub.watching(rig.place) as w:
        helper = await rig.spawner.nth(0)
        helper.state("starting")
        await _state(w, "starting")
        helper.die(1)
        assert (await _state(w, "failed"))["reason"] == "ended"
        await rig.spawner.nth(1)


# ── no page: the browser runs only for the agent (ADR-122 §2) ─────────


async def test_no_page_is_off_and_takes_the_old_picture_with_it(rig):
    """The helper says ``off`` / ``no_page`` while no browser runs: watching
    starts none. The picture of the run before goes with it."""
    async with rig.hub.watching(rig.place) as one:
        helper = await rig.spawner.nth(0)
        helper.state()
        helper.picture()
        n, _ = await _picture(one)
        one.seen(n)
        helper.json({"type": "state", "screen": "off", "reason": "no_page", "width": None, "height": None,
                     "page": None})
        got = await _state(one, "off")
        assert got["reason"] == "no_page" and got["width"] is None and got["page"] is None
        async with rig.hub.watching(rig.place) as late:
            assert (await _next(late))["reason"] == "no_page"
            await _nothing_for(late)
        assert len(rig.spawner.helpers) == 1 and helper.returncode is None, "off from the helper is not an end"
        helper.state()  # the agent opens a page: it comes by itself
        helper.picture(JPEG + b"new")
        _, body = await _picture(one)
        assert body == JPEG + b"new"
