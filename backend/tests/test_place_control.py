"""ADR-122 §5: who has control of a computer's browser, and how it always
ends (``services/place_control.py``). The keeper's half is a stand-in that
keeps to what ``place-screen --op`` answers; Redis is fakeredis, so a second
:class:`Control` on it is a backend that started again."""
from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass

import fakeredis.aioredis
import pytest

from app.services import place_control
from app.services.place_control import Control, NotTaken

ME, YOU = str(uuid.uuid4()), str(uuid.uuid4())
MARKER = "Zebrafink-Grün-7731"  # lang-de-ok


class FakeKeeper:
    """The keeper's half as ``place-screen --op`` says it."""

    def __init__(self) -> None:
        self.person = False
        self.door = "open"
        self.asked: list[str] = []
        self.take_says: dict | None = None  # an error instead of a take
        self.fails: set[str] = set()  # ops that raise (Docker away)
        self.hold_done: asyncio.Event | None = None  # done waits for it
        self.order: list[str] = []
        self.takes = 0

    async def __call__(self, place_id: uuid.UUID, op: str) -> dict:
        self.asked.append(op)
        if op in self.fails:
            raise OSError("docker away")
        if op == "take":
            if self.take_says is not None:
                return self.take_says
            self.person, self.door = True, "closed"
            self.takes += 1
            return {"type": "state", "control": "person", "door": "closed", "take": self.takes}
        elif op == "done":
            if self.hold_done is not None:
                await self.hold_done.wait()
            self.order.append(f"door_open person_input={self.person}")
            self.person, self.door = False, "open"
        elif op == "hold" and not self.person:
            return {"type": "error", "reason": "not_in_control"}
        return {"type": "state", "control": "person" if self.person else "agent", "door": self.door}

    def restart(self) -> None:
        self.person, self.door = False, "open"


@dataclass
class Look:
    state: str | None


class World:
    def __init__(self) -> None:
        self.redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
        self.keeper = FakeKeeper()
        self.place, self.chat = uuid.uuid4(), uuid.uuid4()
        self.look_state: str | None = "on"
        self.access_is = "ok"
        self.langs = {ME: "de", YOU: "en"}
        self.said: dict[str, str] = {}  # message id -> text, as the chat stores it (an id once)
        self.say_calls: list[str] = []
        self.say_fails = 0
        self.kept: list[uuid.UUID] = []
        self.notified = 0
        self.sent: list[dict] = []
        self.sent_takes: list[int | None] = []
        self.channel = True
        self.now = 1000.0

    def control(self) -> Control:
        async def redis():
            return self.redis

        async def look(_):
            return Look(self.look_state)

        async def keep(place_id):
            self.kept.append(place_id)

        async def say(*, place_id, chat_id, user_id, message_id, text):
            self.say_calls.append(message_id)
            if self.say_fails:
                self.say_fails -= 1
                raise RuntimeError("agent unreachable")
            assert user_id in (ME, YOU) and chat_id == self.chat and place_id == self.place
            self.keeper.order.append("message")
            self.said.setdefault(message_id, text)

        async def access(user_id, chat_id, place_id):
            return self.access_is

        async def lang(user_id):
            return self.langs[user_id]

        def notify(_):
            self.notified += 1

        def send(_, event, take):
            if self.channel:
                self.sent.append(event)
                self.sent_takes.append(take)
            return self.channel

        return Control(ask=self.keeper, redis=redis, look=look, keep=keep, say=say, access=access, lang=lang,
                       notify=notify, send=send, clock=lambda: self.now)


@pytest.fixture
def world():
    return World()


@pytest.fixture
def control(world):
    return world.control()


async def _record(world) -> dict | None:
    raw = await world.redis.get(place_control.KEY + str(world.place))
    return json.loads(raw) if raw else None


# ── take ────────────────────────────────────────────────────────────────


async def test_take_gives_control_only_after_the_keeper_confirms_the_cut(world, control):
    assert control.view(world.place, ME, "agent") == "agent"
    await control.take(world.place, world.chat, ME)
    assert world.keeper.asked == ["take"] and world.keeper.person
    assert control.view(world.place, ME, "person") == "you"
    assert control.view(world.place, YOU, "person") == "other"
    assert control.view(world.place, ME, "agent") == "agent", "never 'you' while the keeper says otherwise"
    assert (await _record(world))["state"] == "held" and world.kept == [world.place]


async def test_one_person_at_a_time(world, control):
    await control.take(world.place, world.chat, ME)
    with pytest.raises(NotTaken, match="other_has_control"):
        await control.take(world.place, world.chat, YOU)
    with pytest.raises(NotTaken, match="other_has_control"):
        await control.done(world.place, YOU)
    assert world.keeper.asked == ["take"]


async def test_two_takes_at_once_give_control_to_one(world):
    one, two = world.control(), world.control()  # also two processes on one Redis
    got = await asyncio.gather(one.take(world.place, world.chat, ME), two.take(world.place, world.chat, YOU),
                               return_exceptions=True)
    assert sorted(type(g).__name__ for g in got) == ["NoneType", "NotTaken"]
    assert world.keeper.asked.count("take") == 1


@pytest.fixture(params=[
    ({"type": "error", "reason": "cut_unconfirmed"}, "cut_unconfirmed"),
    ({"type": "error", "reason": "door_taken"}, "door_taken"),
    ({"type": "error", "reason": "no_browser"}, "no_browser"),
    ({"type": "error", "reason": "no_keeper"}, "no_browser"),
    ({"type": "error", "reason": "browser_not_answering"}, "failed"),
    ({"type": "state", "control": "person", "door": "open"}, "failed"),
], ids=lambda c: c[1] + "-" + str(c[0].get("reason") or c[0].get("door")))
def refused_take(request):
    return request.param


async def test_a_take_that_fails_says_why_and_gives_nothing(world, control, refused_take):
    answer, reason = refused_take
    world.keeper.take_says = answer
    with pytest.raises(NotTaken) as exc:
        await control.take(world.place, world.chat, ME)
    assert exc.value.reason == reason
    assert await _record(world) is None and control.view(world.place, ME, "person") == "agent"
    assert control.input(world.place, ME, {"type": "text", "text": "x"}) == "not_allowed" and world.sent == []


@pytest.fixture(params=[
    ("de", "Ich bin fertig im Browser."),  # lang-de-ok
    ("en", "I'm done in the browser."),
], ids=["de", "en"])
def spoken(request):
    """A language of the device and what the give-back says in it."""
    return request.param


async def test_a_take_can_set_the_message_language(world, control, spoken):
    lang, expected = spoken
    world.langs[ME] = "de" if lang == "en" else "en"
    await control.take(world.place, world.chat, ME, lang)
    await control.done(world.place, ME)
    assert list(world.said.values()) == [expected]


@pytest.fixture(params=[None, "fr", "DE", "", 3, ["de"], {"de": 1}, True], ids=repr)
def no_language(request):
    return request.param


async def test_an_unknown_take_language_uses_the_account_setting_and_never_breaks_take(world, control, no_language):
    await control.take(world.place, world.chat, ME, no_language)
    await control.done(world.place, ME)
    assert list(world.said.values()) == ["Ich bin fertig im Browser."]  # lang-de-ok
    assert await _record(world) is None


async def test_a_retake_while_holding_updates_the_language(world, control):
    world.langs[ME] = "de"
    await control.take(world.place, world.chat, ME, "en")
    await control.take(world.place, world.chat, ME, "de")
    await control.done(world.place, ME)
    assert list(world.said.values()) == ["Ich bin fertig im Browser."]  # lang-de-ok


async def test_the_language_of_a_take_also_holds_for_the_left_message(world, control):
    world.langs[ME] = "de"
    await control.take(world.place, world.chat, ME, "en")
    world.now += place_control.LINE_GONE_S + 1
    await control.tick()
    assert list(world.said.values()) == ["The person left the browser."]


async def test_a_take_whose_answer_is_lost_gives_back_and_tells_the_agent(world, control):
    world.keeper.fails = {"take"}
    with pytest.raises(NotTaken, match="failed"):
        await control.take(world.place, world.chat, ME)
    assert world.keeper.asked == ["take", "done"]
    assert list(world.said.values()) == ["Die Person hat den Browser verlassen."]
    assert await _record(world) is None


# ── input ───────────────────────────────────────────────────────────────


async def test_input_only_from_the_person_with_control(world, control):
    """Sabotage 2: input of another person."""
    event = {"type": "text", "text": MARKER}
    assert control.input(world.place, ME, event) == "not_allowed", "before the take"
    await control.take(world.place, world.chat, ME)
    assert control.input(world.place, YOU, event) == "other_has_control"
    assert control.input(world.place, ME, event) is None
    assert world.sent == [event]
    world.channel = False
    assert control.input(world.place, ME, event) == "no_browser"


async def test_each_input_carries_the_number_of_its_take(world, control):
    """The keeper refuses a line of another take: what A typed, still on its
    way after A's done and B's take, never types into B's control."""
    event = {"type": "text", "text": "x"}
    await control.take(world.place, world.chat, ME)
    control.input(world.place, ME, event)
    assert (await _record(world))["take"] == 1
    await control.done(world.place, ME)
    await control.take(world.place, world.chat, YOU)
    control.input(world.place, YOU, event)
    assert world.sent_takes == [1, 2]


async def test_a_take_without_a_number_gives_nothing(world, control):
    """A keeper that does not say the number of the take (an older image)
    would refuse every line: the take fails and the door opens again."""
    world.keeper.take_says = {"type": "state", "control": "person", "door": "closed"}
    with pytest.raises(place_control.NotTaken):
        await control.take(world.place, world.chat, ME)
    assert control.view(world.place, ME, "person") != "you"


async def test_input_too_fast_is_refused(world, control):
    await control.take(world.place, world.chat, ME)
    answers = [control.input(world.place, ME, {"type": "mouse", "kind": "move", "x": 0.1, "y": 0.1})
               for _ in range(400)]
    assert answers.count(None) <= place_control.EVENTS_BURST + 5 and "too_fast" in answers
    text = [control.input(world.place, ME, {"type": "text", "text": "x" * 4000}) for _ in range(5)]
    assert "too_fast" in text


async def test_a_mouse_up_is_counted_but_never_refused(world, control):
    """A button let go must reach the place even when too fast: else it
    stays down for whoever comes next."""
    await control.take(world.place, world.chat, ME)
    up = {"type": "mouse", "kind": "up", "x": 0.1, "y": 0.1, "button": "left", "clicks": 1}
    move = {"type": "mouse", "kind": "move", "x": 0.1, "y": 0.1}
    while control.input(world.place, ME, move) is None:
        pass
    assert all(control.input(world.place, ME, up) is None for _ in range(50))
    assert control.input(world.place, ME, move) == "too_fast", "the ups were counted"


# ── done ────────────────────────────────────────────────────────────────


async def test_done_shuts_input_opens_the_door_and_tells_the_agent_once(world, control):
    await control.take(world.place, world.chat, ME)
    await control.done(world.place, ME)
    assert world.keeper.order == ["door_open person_input=True", "message"]
    assert list(world.said.values()) == ["Ich bin fertig im Browser."], "in the person's language"  # lang-de-ok
    assert await _record(world) is None and control.view(world.place, ME, "agent") == "agent"
    assert control.input(world.place, ME, {"type": "text", "text": "x"}) == "not_allowed"
    await control.done(world.place, ME)
    assert len(world.say_calls) == 1, "a second done says nothing"


async def test_input_is_shut_before_the_door_opens(world, control):
    await control.take(world.place, world.chat, ME)
    world.keeper.hold_done = asyncio.Event()
    done = asyncio.create_task(control.done(world.place, ME))
    for _ in range(50):
        if "done" in world.keeper.asked:
            break
        await asyncio.sleep(0.01)
    assert control.input(world.place, ME, {"type": "text", "text": MARKER}) == "not_allowed"
    world.keeper.hold_done.set()
    await done


async def test_two_dones_at_once_and_a_line_that_drops_in_the_middle_say_it_once(world, control):
    """Sabotage 4: a double message after done."""
    await control.take(world.place, world.chat, ME)
    world.keeper.hold_done = asyncio.Event()
    first = asyncio.create_task(control.done(world.place, ME))
    second = asyncio.create_task(control.done(world.place, ME))
    await asyncio.sleep(0.05)
    first.cancel()  # the person's socket went away in the middle
    world.keeper.hold_done.set()
    await second
    with pytest.raises(asyncio.CancelledError):
        await first
    await asyncio.sleep(0.05)
    assert len(world.said) == 1 and len(set(world.say_calls)) == 1
    assert await _record(world) is None


async def test_a_line_that_drops_during_done_still_gives_back_at_once(world, control):
    await control.take(world.place, world.chat, ME)
    world.keeper.hold_done = asyncio.Event()
    done = asyncio.create_task(control.done(world.place, ME))
    await asyncio.sleep(0.05)
    done.cancel()  # the socket that asked went away
    world.keeper.hold_done.set()
    await asyncio.sleep(0.05)
    assert list(world.said.values()) == ["Ich bin fertig im Browser."] and await _record(world) is None  # lang-de-ok


async def test_a_message_that_did_not_go_out_goes_again_with_the_same_id(world, control):
    await control.take(world.place, world.chat, ME)
    world.say_fails = 1
    await control.done(world.place, ME)
    assert (await _record(world))["state"] == "returning"
    assert control.view(world.place, ME, "person") == "agent"
    await world.control().tick()  # the next round, also after a restart
    assert len(world.say_calls) == 2 and len(set(world.say_calls)) == 1 and len(world.said) == 1
    assert await _record(world) is None


# ── the ends nobody chose ───────────────────────────────────────────────


async def test_a_line_that_drops_keeps_the_agent_out_and_the_same_person_gets_control_back(world, control):
    await control.take(world.place, world.chat, ME)
    world.now += 200  # gone for 200 s
    await control.tick()
    assert world.keeper.person and control.view(world.place, ME, "person") == "you"
    await control.line(world.place, ME)  # back
    world.now += 200
    await control.tick()
    assert world.keeper.person and world.said == {}


async def test_a_line_that_drops_lets_go_of_every_key_at_once(world, control):
    """A held mouse button or ctrl must not stay pressed while the person is
    away; their control stays."""
    await control.take(world.place, world.chat, ME)
    await control.left(world.place, YOU)
    assert "release" not in world.keeper.asked, "not the holder: nothing to let go"
    await control.left(world.place, ME)
    assert world.keeper.asked[-1] == "release" and world.keeper.person
    world.keeper.fails.add("release")
    await control.left(world.place, ME)  # Docker away: no error for the route
    assert control.view(world.place, ME, "person") == "you"


async def test_five_minutes_without_a_line_give_back(world, control):
    await control.take(world.place, world.chat, ME)
    world.now += place_control.LINE_GONE_S + 1
    await control.tick()
    assert not world.keeper.person and await _record(world) is None
    assert list(world.said.values()) == ["Die Person hat den Browser verlassen."]


async def test_a_held_place_is_kept_awake_and_its_keeper_hold_renewed(world, control):
    await control.take(world.place, world.chat, ME)
    world.kept.clear()
    await control.tick()
    assert world.kept == [world.place] and world.keeper.asked[-1] == "hold"


async def test_after_a_backend_restart_control_goes_on_from_redis(world, control):
    await control.take(world.place, world.chat, ME)
    again = world.control()  # a new process, nothing in memory
    assert again.view(world.place, ME, "person") == "agent"
    await again.refresh(world.place)
    assert again.view(world.place, ME, "person") == "you"
    assert again.input(world.place, ME, {"type": "text", "text": "x"}) is None
    await again.done(world.place, ME)
    assert list(world.said.values()) == ["Ich bin fertig im Browser."]  # lang-de-ok


async def test_a_keeper_that_started_again_ends_control_and_the_agent_hears_it(world, control):
    await control.take(world.place, world.chat, ME)
    world.keeper.restart()
    await control.tick()
    assert await _record(world) is None
    assert list(world.said.values()) == ["Die Person hat den Browser verlassen."]


@pytest.fixture(params=["off", "failed", None, "disabled"], ids=lambda s: f"place_{s}")
def place_gone(request):
    return request.param


async def test_a_place_that_sleeps_or_is_removed_ends_control_without_waking_it(world, control, place_gone):
    await control.take(world.place, world.chat, ME)
    world.look_state = place_gone
    await control.tick()
    assert await _record(world) is None and world.said == {}
    assert world.keeper.asked == ["take"], "no keeper is asked: there is none"


async def test_a_starting_place_waits_for_the_next_round(world, control):
    await control.take(world.place, world.chat, ME)
    world.look_state = "starting"
    world.now += place_control.LINE_GONE_S + 1
    await control.tick()
    assert (await _record(world))["state"] == "held"


async def test_an_archived_chat_opens_the_door_without_a_message(world, control):
    await control.take(world.place, world.chat, ME)
    world.access_is = "archived"
    await control.tick()
    assert not world.keeper.person and await _record(world) is None and world.said == {}


async def test_lost_access_gives_back(world, control):
    await control.take(world.place, world.chat, ME)
    world.access_is = "lost"
    await control.tick()
    assert not world.keeper.person and list(world.said.values()) == ["Die Person hat den Browser verlassen."]


async def test_a_take_that_never_finished_is_given_back(world, control):
    rec = place_control.Record(place=str(world.place), user=ME, chat=str(world.chat), lang="en",
                               state="taking", since=world.now, seen=world.now)
    await world.redis.set(place_control.KEY + str(world.place), json.dumps(rec.__dict__))
    await control.tick()
    assert await _record(world) is not None, "not yet: it may still be under way"
    world.now += place_control.TAKING_S + 1
    await control.tick()
    assert await _record(world) is None and list(world.said.values()) == ["The person left the browser."]


async def test_docker_away_while_giving_back_is_tried_again(world, control):
    await control.take(world.place, world.chat, ME)
    world.keeper.fails = {"done"}
    await control.done(world.place, ME)
    assert (await _record(world))["state"] == "returning" and world.said == {}
    world.keeper.fails = set()
    await control.tick()
    assert await _record(world) is None and len(world.said) == 1


async def test_nothing_typed_goes_into_the_record(world, control, caplog):
    caplog.set_level("DEBUG")
    await control.take(world.place, world.chat, ME)
    control.input(world.place, ME, {"type": "text", "text": MARKER})
    control.input(world.place, YOU, {"type": "text", "text": MARKER})
    assert MARKER not in json.dumps(await _record(world)) and MARKER not in caplog.text


def test_many_mouse_ups_do_not_shut_the_person_out_afterwards():
    bucket = place_control._Bucket()
    for _ in range(10_000):
        assert bucket.take(0, always=True)
    bucket.at -= 0.1  # a tenth of a second later
    assert bucket.take(0)


async def test_the_view_hears_of_every_change_whatever_came_first(world, control):
    """Live, the keeper's own state came before the record said ``held``: the
    screen was told nothing more, and the person who had control never saw it."""
    told: list[tuple[str, str]] = []
    control._notify = lambda place: told.append((control.view(place, ME, "person"), control.view(place, YOU, "person")))
    await control.take(world.place, world.chat, ME)
    assert told[-1] == ("you", "other")
    world.say_fails = 1  # the message goes later: the record stays for a round
    await control.done(world.place, ME)
    assert ("agent", "agent") in told, "control back is told before the record is gone"
    await control.tick()
    assert told[-1] == ("agent", "agent") and control._known == {}
