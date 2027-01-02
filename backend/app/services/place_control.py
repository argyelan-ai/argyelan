"""A person takes over the browser of a chat's own computer (ADR-122 §5,
bauplan B6).

One control per place, held by one person: whoever may write in the chat
(an admin who sees it). The fact "a person has control" lives in Redis
(:data:`KEY`), so that it outlives a restart of the backend; the keeper in the
place holds its own half (the door is cut, input passes) and lets go by
itself when MC stops renewing it (the keeper's ``HOLD_S``). The two never
leave the agent locked out for ever:

========================  ====================================================
what happens              how it ends
========================  ====================================================
``done``                  input shut, door open, control ``agent``, then the
                          person's message "I'm done in the browser." Exactly
                          once: the message id is fixed when control flips.
the line drops            the agent stays out; the same person gets control
                          back when they return. After :data:`LINE_GONE_S`
                          without a line: given back with "The person left the
                          browser."
the backend restarts      the record stays; the reaper goes on from it.
the keeper restarts       its door is open; the reaper finds no control in it
                          and gives back with the "left" message.
the place sleeps, is off  no keeper, no door: the record goes, no message
or removed                (it would wake the place). A held place is kept
                          awake, so this is only an end on purpose.
the chat is archived      door open, record gone, no message (no agent runs
                          an archived chat).
access lost               given back with the "left" message.
MC, Redis gone            the keeper lets go after its ``HOLD_S``.
========================  ====================================================

Nothing a person types is written to a log, an error, the record or the
database: events pass through :meth:`Control.input` to the helper's stdin
and nowhere else.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field, replace
from typing import Any

logger = logging.getLogger("mc.place_control")

KEY = "mc:place:control:"
#: Without a line from the person for so long, control goes back.
LINE_GONE_S = 300.0
#: A take that never finished (the backend ended in the middle).
TAKING_S = 120.0
#: The reaper's round; well inside the keeper's HOLD_S and the watch lease.
TICK_S = 30.0
#: A held place's watch lease (``places.watch``): it does not fall asleep.
KEEP_AWAKE_S = 120
#: One question to the keeper (the browser may have to start first).
ASK_S = 75.0
#: A message that does not go out is tried so often, once a round.
SAY_TRIES = 10
#: Input rate: events a second (and a burst), characters a second.
EVENTS_S, EVENTS_BURST = 60.0, 120.0
CHARS_S, CHARS_BURST = 4000.0, 8000.0

TEXTS = {
    "done": {"en": "I'm done in the browser.", "de": "Ich bin fertig im Browser."},
    "left": {"en": "The person left the browser.", "de": "Die Person hat den Browser verlassen."},
    "open": {"en": "{name} is allowed until {until}, go on.",
             "de": "{name} ist bis {until} erlaubt, mach weiter."},
    "open_now": {"en": "{name} is allowed now, go on.",
                 "de": "{name} ist jetzt erlaubt, mach weiter."},
}
#: What the keeper says in the words of interface A.
_TAKE_REASONS = {"door_taken": "door_taken", "cut_unconfirmed": "cut_unconfirmed", "no_browser": "no_browser",
                 "no_keeper": "no_browser"}
#: Place states in which there is no keeper with a door any more.
_GONE = frozenset({None, "off", "failed", "disabled"})


class NotTaken(Exception):
    """A take, done or input that did nothing; ``reason`` is a code of
    interface A, never anything the person sent."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class Record:
    place: str
    user: str
    chat: str
    lang: str = "en"
    state: str = "taking"  # taking | held | returning
    since: float = 0.0
    seen: float = 0.0
    msg: str | None = None
    why: str | None = None  # done | left | None (no message)
    tries: int = 0
    take: int | None = None  # the keeper's number of this take; each input line carries it

    @classmethod
    def load(cls, raw: Any) -> Record | None:
        try:
            doc = json.loads(raw)
            return cls(**{k: doc[k] for k in cls.__dataclass_fields__ if k in doc})
        except (TypeError, ValueError, KeyError):
            return None


@dataclass
class _Bucket:
    events: float = EVENTS_BURST
    chars: float = CHARS_BURST
    at: float = field(default_factory=time.monotonic)

    def take(self, chars: int, *, always: bool = False) -> bool:
        """``always``: counted, never refused (a mouse button let go)."""
        now = time.monotonic()
        gone, self.at = now - self.at, now
        self.events = min(EVENTS_BURST, self.events + gone * EVENTS_S)
        self.chars = min(CHARS_BURST, self.chars + gone * CHARS_S)
        if not always and (self.events < 1 or self.chars < chars):
            return False
        self.events = max(0.0, self.events - 1)  # many of them must not shut the person out for minutes
        self.chars -= chars
        return True


Ask = Callable[[uuid.UUID, str], Awaitable[dict]]


class Control:
    def __init__(self, *, ask: Ask, redis: Callable[[], Awaitable[Any]], look: Callable[[uuid.UUID], Awaitable[Any]],
                 keep: Callable[[uuid.UUID], Awaitable[Any]], say: Callable[..., Awaitable[None]],
                 access: Callable[[str, str, uuid.UUID], Awaitable[str]], lang: Callable[[str], Awaitable[str]],
                 notify: Callable[[uuid.UUID], None], send: Callable[[uuid.UUID, dict, int | None], bool],
                 clock: Callable[[], float] = time.time, line_gone_s: float = LINE_GONE_S,
                 taking_s: float = TAKING_S) -> None:
        self._ask, self._redis, self._look, self._keep, self._say = ask, redis, look, keep, say
        self._access, self._lang, self._notify, self._send = access, lang, notify, send
        self._clock, self.line_gone_s, self.taking_s = clock, line_gone_s, taking_s
        self._known: dict[uuid.UUID, Record] = {}  # what Redis says, for the view
        self._locks: dict[uuid.UUID, asyncio.Lock] = {}
        self._buckets: dict[tuple[uuid.UUID, str], _Bucket] = {}
        self._jobs: set[asyncio.Task] = set()

    # -- the record -----------------------------------------------------

    def _lock(self, place_id: uuid.UUID) -> asyncio.Lock:
        return self._locks.setdefault(place_id, asyncio.Lock())

    async def _get(self, place_id: uuid.UUID) -> Record | None:
        raw = await (await self._redis()).get(KEY + str(place_id))
        rec = Record.load(raw) if raw is not None else None
        self._remember(place_id, rec)
        return rec

    async def _put(self, rec: Record, *, new: bool = False) -> bool:
        ok = await (await self._redis()).set(KEY + rec.place, json.dumps(asdict(rec)), nx=new)
        if ok:
            self._remember(uuid.UUID(rec.place), rec)
        return bool(ok)

    async def _drop(self, rec: Record) -> None:
        await (await self._redis()).delete(KEY + rec.place)
        self._remember(uuid.UUID(rec.place), None)

    def _remember(self, place_id: uuid.UUID, rec: Record | None) -> None:
        before = self._known.get(place_id)
        if rec is None:
            self._known.pop(place_id, None)
        else:
            self._known[place_id] = replace(rec)  # a copy: the caller goes on changing its own
        if (before and (before.user, before.state)) != (rec and (rec.user, rec.state)):
            self._notify(place_id)

    async def refresh(self, place_id: uuid.UUID) -> None:
        """What Redis says now, for :meth:`view` (a socket that opens)."""
        try:
            await self._get(place_id)
        except Exception:  # noqa: BLE001 — the view says agent until the next look
            logger.warning("place_control_unknown place=%s", place_id)

    def view(self, place_id: uuid.UUID, user_id: str, keeper: str | None) -> str:
        """``you``, ``other`` or ``agent`` for this person. ``you`` only while
        the keeper itself says a person has control: never before the cut
        is confirmed, never after the keeper let go."""
        rec = self._known.get(place_id)
        if rec is None or rec.state == "returning":
            return "agent"
        if rec.user != user_id:
            return "other"
        return "you" if rec.state == "held" and keeper == "person" else "agent"

    def holds(self, place_id: uuid.UUID, user_id: str) -> bool:
        rec = self._known.get(place_id)
        return rec is not None and rec.state == "held" and rec.user == user_id

    # -- take ------------------------------------------------------------

    async def take(self, place_id: uuid.UUID, chat_id: uuid.UUID, user_id: str, lang: str | None = None) -> None:
        """Control for this person, or :class:`NotTaken` and nothing changed.
        Shielded: a line that drops in the middle does not leave it halfway."""
        await self._shielded(self._take(place_id, chat_id, user_id, lang))

    async def _take(self, place_id: uuid.UUID, chat_id: uuid.UUID, user_id: str, lang: str | None = None) -> None:
        async with self._lock(place_id):
            rec = await self._get(place_id)
            if rec is not None and rec.user != user_id and rec.state != "returning":
                raise NotTaken("other_has_control")
            if rec is not None and rec.state == "returning":
                await self._finish(rec)
                rec = await self._get(place_id)
                if rec is not None:
                    raise NotTaken("failed")
            now = self._clock()
            said = lang if lang in ("de", "en") else None
            if rec is None:
                rec = Record(place=str(place_id), user=user_id, chat=str(chat_id),
                             lang=said or await self._lang(user_id), since=now, seen=now)
                if not await self._put(rec, new=True):
                    raise NotTaken("other_has_control")  # somebody else, a moment earlier
            elif said and rec.lang != said:
                rec.lang = said
                await self._put(rec)
            try:
                answer = await self._ask(place_id, "take")
            except Exception as exc:  # noqa: BLE001 — not known whether the door was cut
                logger.warning("place_control_take_unknown place=%s error=%s", place_id, type(exc).__name__)
                await self._flip(rec, "left")
                await self._finish(rec)
                raise NotTaken("failed") from None
            if answer.get("type") != "state" or answer.get("control") != "person" or answer.get("door") != "closed":
                if rec.state == "taking":
                    await self._drop(rec)  # nothing was cut: the keeper opened its door again
                reason = _TAKE_REASONS.get(answer.get("reason"), "failed")
                logger.info("place_control_refused place=%s reason=%s", place_id, reason)
                raise NotTaken(reason)
            take = answer.get("take")
            if isinstance(take, bool) or not isinstance(take, int):
                # cut, but every line would be refused: give back at once
                with contextlib.suppress(Exception):
                    await self._ask(place_id, "done")
                await self._drop(rec)
                logger.warning("place_control_take_without_number place=%s", place_id)
                raise NotTaken("failed")
            rec.state, rec.seen, rec.take = "held", self._clock(), take
            await self._put(rec)
            logger.info("place_control_taken place=%s", place_id)
        await self._keep_awake(place_id)

    # -- done ------------------------------------------------------------

    async def done(self, place_id: uuid.UUID, user_id: str) -> None:
        """Given back, once: a second ``done`` and a line that drops in the
        middle change nothing more."""
        await self._shielded(self._done(place_id, user_id))

    async def _done(self, place_id: uuid.UUID, user_id: str) -> None:
        async with self._lock(place_id):
            rec = await self._get(place_id)
            if rec is None:
                return  # given back already
            if rec.user != user_id:
                raise NotTaken("other_has_control")
            if rec.state != "returning":
                await self._flip(rec, "done")
            await self._finish(rec)

    async def _flip(self, rec: Record, why: str | None) -> None:
        """The moment control goes back: input shut (the record says so),
        and the message's id fixed, so it is said once whatever follows."""
        rec.state, rec.why, rec.msg = "returning", why, str(uuid.uuid4())
        await self._put(rec)

    async def _finish(self, rec: Record) -> bool:
        """Door open, control agent, the message, the record gone. Each step
        may run again (the reaper does after a fault); the message goes
        once (its id). False: try again later."""
        place_id = uuid.UUID(rec.place)
        try:
            answer = await self._ask(place_id, "done")
        except Exception as exc:  # noqa: BLE001 — Docker away for a moment: the next round
            logger.warning("place_control_give_back_later place=%s error=%s", place_id, type(exc).__name__)
            return False
        if answer.get("type") == "error" and answer.get("reason") != "no_keeper":
            logger.warning("place_control_give_back_later place=%s reason=%s", place_id, answer.get("reason"))
            return False
        self._notify(place_id)
        if rec.why is not None and rec.msg is not None:
            text = TEXTS[rec.why].get(rec.lang, TEXTS[rec.why]["en"])
            try:
                await self._say(place_id=place_id, chat_id=uuid.UUID(rec.chat), user_id=rec.user,
                                message_id=rec.msg, text=text)
            except Exception as exc:  # noqa: BLE001 — stored or not, the same id comes again
                rec.tries += 1
                logger.warning("place_control_message_later place=%s tries=%d error=%s", place_id, rec.tries,
                               type(exc).__name__)
                if rec.tries < SAY_TRIES:
                    await self._put(rec)
                    return False
                logger.error("place_control_message_given_up place=%s", place_id)
        await self._drop(rec)
        logger.info("place_control_given_back place=%s why=%s", place_id, rec.why)
        return True

    async def _shielded(self, coro: Awaitable[None]) -> None:
        job = asyncio.ensure_future(coro)
        self._jobs.add(job)
        job.add_done_callback(self._jobs.discard)
        await asyncio.shield(job)

    # -- the person's line and input -------------------------------------

    async def line(self, place_id: uuid.UUID, user_id: str) -> None:
        """The holder's screen is open: their control stays."""
        async with self._lock(place_id):
            rec = await self._get(place_id)
            if rec is not None and rec.user == user_id and rec.state == "held":
                rec.seen = self._clock()
                await self._put(rec)

    async def left(self, place_id: uuid.UUID, user_id: str) -> None:
        """A screen of the holder closed: the keeper lets go of every key and
        button now (control stays theirs). Best effort: never an error for
        the route."""
        if not self.holds(place_id, user_id):
            return
        try:
            await self._ask(place_id, "release")
        except Exception as exc:  # noqa: BLE001 — Docker away; done or the reaper lets go later
            logger.warning("control_release_failed place=%s error=%s", place_id, type(exc).__name__)

    def input(self, place_id: uuid.UUID, user_id: str, event: dict) -> str | None:
        """One checked event to the place, or why not. Never logged."""
        rec = self._known.get(place_id)
        if rec is None or rec.state != "held":
            return "not_allowed"
        if rec.user != user_id:
            return "other_has_control"
        bucket = self._buckets.setdefault((place_id, user_id), _Bucket())
        up = event["type"] == "mouse" and event.get("kind") == "up"  # refused, a button would stay down
        if not bucket.take(len(event.get("text", "")) if event["type"] == "text" else 0, always=up):
            return "too_fast"
        return None if self._send(place_id, event, rec.take) else "no_browser"

    # -- the reaper --------------------------------------------------------

    async def tick(self) -> None:
        """One round over every control: keep, end, finish (see the table)."""
        redis = await self._redis()
        keys = [k async for k in redis.scan_iter(match=KEY + "*")]
        for key in keys:
            try:
                name = key.decode() if isinstance(key, bytes) else str(key)
                await self._one(uuid.UUID(name[len(KEY):]))
            except Exception as exc:  # noqa: BLE001 — one place, never the round
                logger.error("place_control_round_failed error=%s", type(exc).__name__)

    async def _one(self, place_id: uuid.UUID) -> None:
        async with self._lock(place_id):
            rec = await self._get(place_id)
            if rec is None:
                return
            look = await self._look(place_id)
            state = getattr(look, "state", None)
            if state in _GONE:
                await self._drop(rec)  # no keeper, no door; a message would only wake it
                logger.info("place_control_ended place=%s why=place_%s", place_id, state)
                return
            if state != "on":
                return  # starting, paused: looked at again next round
            now = self._clock()
            if rec.state == "taking" and now - rec.since > self.taking_s:
                await self._flip(rec, "left")
            elif rec.state == "held":
                access = await self._access(rec.user, rec.chat, place_id)
                if access == "archived":
                    await self._flip(rec, None)
                elif access != "ok" or now - rec.seen > self.line_gone_s:
                    await self._flip(rec, "left")
                else:
                    await self._keep_awake(place_id)
                    answer = await self._ask(place_id, "hold")
                    if answer.get("type") == "error" and answer.get("reason") in ("not_in_control", "no_keeper"):
                        logger.info("place_control_ended place=%s why=keeper_let_go", place_id)
                        await self._flip(rec, "left")
            if rec.state == "returning":
                await self._finish(rec)

    async def _keep_awake(self, place_id: uuid.UUID) -> None:
        try:
            await self._keep(place_id)
        except Exception:  # noqa: BLE001 — renewed again next round
            pass

    async def run(self, tick_s: float = TICK_S) -> None:  # pragma: no cover - the process's loop
        while True:
            try:
                await self.tick()
            except Exception as exc:  # noqa: BLE001
                logger.error("place_control_round_failed error=%s", type(exc).__name__)
            await asyncio.sleep(tick_s)


# ── MC's own parts ───────────────────────────────────────────────────────


async def ask_keeper(place_id: uuid.UUID, op: str) -> dict:
    """``docker exec -u screen <place> place-screen --op <op>``: one JSON line."""
    from app.services import docker_gateway, place_screen

    proc = await docker_gateway.create_subprocess(
        ["exec", "-u", place_screen.USER, place_screen.place_name(place_id), place_screen.HELPER, "--op", op],
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        line = await asyncio.wait_for(proc.stdout.readline(), ASK_S)
        code = await asyncio.wait_for(proc.wait(), 5)
    except asyncio.TimeoutError:
        proc.kill()
        raise
    if code in (1, 126, 127) and not line:
        return {"type": "error", "reason": "no_keeper"}  # a computer from before the screen
    try:
        doc = json.loads(line[:4096])
    except ValueError:
        return {"type": "error", "reason": "failed"}
    if not isinstance(doc, dict):
        return {"type": "error", "reason": "failed"}
    if doc.get("type") == "state":
        out = {"type": "state", "control": "person" if doc.get("control") == "person" else "agent",
               "door": doc.get("door") if doc.get("door") in ("open", "closed", "cut_failed", "taken") else None}
        take = doc.get("take")
        if isinstance(take, int) and not isinstance(take, bool):
            out["take"] = take
        return out
    reason = doc.get("reason")
    return {"type": "error", "reason": reason if isinstance(reason, str) and reason.isidentifier() else "failed"}


async def say_as_person(*, place_id: uuid.UUID, chat_id: uuid.UUID, user_id: str, message_id: str, text: str) -> None:
    """The person's message into the chat, the path every message takes
    (``chat_messages.send``): a running turn gets it, else one begins."""
    from app import database
    from app.models.user import User
    from app.services import chat_messages
    from app.services.chat_place import Refused, place_of

    async with database.async_session_maker() as s:
        user = await s.get(User, uuid.UUID(user_id))
        if user is None:
            return
        try:
            place = await place_of(s, user, chat_id)
        except Refused as exc:
            if exc.reason in ("chat_gone", "chat_archived"):
                return  # nobody to tell
            raise
    if place.place_id != place_id:
        return
    try:
        await chat_messages.send(place, user, message_id, text, [], by_mc=True)
    except Refused as exc:
        if exc.reason == "message_id_conflict":
            return
        raise


async def access_of(user_id: str, chat_id: str, place_id: uuid.UUID) -> str:
    """``ok``, ``archived`` or ``lost``: may this person still write in the chat."""
    from app import database
    from app.auth import Role, has_role
    from app.models.user import User
    from app.services import chat_record

    async with database.async_session_maker() as s:
        user = await s.get(User, uuid.UUID(user_id))
        if user is None or not has_role(user, Role.ADMIN):
            return "lost"
        chat = await chat_record.get_chat(s, user, uuid.UUID(chat_id))
        if chat is None or chat.place_id != place_id:
            return "lost"
        return "archived" if chat.archived_at is not None else "ok"


async def language_of(user_id: str) -> str:
    """The person's UI language (``ui_language``), English without one."""
    from sqlmodel import select

    from app import database
    from app.models.user import UserSettings

    try:
        async with database.async_session_maker() as s:
            row = (await s.exec(select(UserSettings).where(UserSettings.user_id == uuid.UUID(user_id),
                                                           UserSettings.key == "ui_language"))).first()
    except Exception:  # noqa: BLE001
        return "en"
    value = row.value if row is not None and isinstance(row.value, dict) else {}
    return "de" if value.get("language") == "de" else "en"


async def keep_awake(place_id: uuid.UUID) -> None:
    from app.services import places

    await places.manager().watch(place_id, KEEP_AWAKE_S, wait=False)


_control: Control | None = None


def control() -> Control:
    global _control
    if _control is None:
        from app.redis_client import get_redis
        from app.services import place_screen

        hub = place_screen.hub()
        _control = Control(ask=ask_keeper, redis=get_redis, look=place_screen.look_place, keep=keep_awake,
                           say=say_as_person, access=access_of, lang=language_of, notify=hub.poke, send=hub.input)
    return _control
