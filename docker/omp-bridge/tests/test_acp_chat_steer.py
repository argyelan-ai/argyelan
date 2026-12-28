#!/usr/bin/env python3
"""A message a person sends while the agent works goes into the turn that runs
(ADR-117 §9, `steer`): once, in its order, and never silently lost.

The recordings in `fixtures/steering` are of omp 18.14.2 over ACP: the wire
(`*.ndjson`) and omp's own record of a session (`record-*.jsonl`). Shortened,
and what people and the model said is replaced; ids, times, outcomes and the
order are as they came."""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import acp_chat  # noqa: E402
import acp_chat_delivery as delivery  # noqa: E402
import acp_client  # noqa: E402
import chat_journal  # noqa: E402
from acp_journal_mapper import JournalMapper  # noqa: E402
from test_acp_chat import SESSION_RESULT, FakeClient, make_session, read_lines, user_texts  # noqa: E402
from test_acp_chat_interrupted import prompts, wait_for  # noqa: E402
from test_acp_chat_journal import kill, lines  # noqa: E402
from test_acp_chat_journal import start as start_with_journal  # noqa: E402

RECORDED = HERE / "fixtures" / "steering"
A, B, C, D = ("m-1", "m-2", "m-3", "m-4")
STEER = "Also say the word ZEBRA."


def recorded(name: str) -> list[dict]:
    return [json.loads(line) for line in (RECORDED / name).read_text().splitlines()]


class Steered(FakeClient):
    """Keeps what steers as omp 18.14.2 does (measured): in a queue of its own
    until the model takes its next step. A Stop leaves it there, and then the
    model gets it with the next prompt, behind it. Only dropping the session
    (`session/close`) or the end of the process empties it.

    `outcomes`: what each `_session/steering` answers, True / False / an
    exception; the last one stays. `on_steer`: runs inside the call. `model`:
    all the model was given, in its order. `folder`: where its record goes.

    A session that is opened again has forgotten its mode, and keeps its model
    and level (measured); what is allowed "always" is gone too, which only the
    agent itself remembers. `modes`: the one each prompt met. `tells`: whether
    the opening is answered with the settings. `takes_mode`: False = refused."""

    def __init__(self, *, outcomes=(True,), on_steer=None, can=True, can_close=True, **kw):
        super().__init__(session_result=SESSION_RESULT, **kw)
        self.settings = {"mode": "default", "thinking": "medium"}
        self.modes: list[str] = []
        self.tells = self.takes_mode = True
        self.can_steer = can
        self.can_close = can_close
        self.can_resume = True
        self.outcomes = list(outcomes)
        self.on_steer = on_steer
        self.on_close = lambda: None
        self.held: list[tuple[int, str]] = []
        self.model: list[str] = []
        self.is_open = True
        self.fails: Exception | None = None  # how the turn that runs ends
        self.folder: Path | None = None

    def _options(self) -> list[dict]:
        mode = {"id": "mode", "category": "mode", "options": [{"value": "default"}, {"value": "plan"}]}
        return [{**o, "currentValue": self.settings.get(o["id"], o.get("currentValue"))}
                for o in [mode, *SESSION_RESULT["configOptions"]]]

    def new_session(self, cwd, mcp_servers=None, timeout=60.0):
        made = super().new_session(cwd, mcp_servers, timeout)
        self.last_session_result["configOptions"] = self._options()
        return made

    def set_config_option(self, session_id, key, value, timeout=30.0):
        super().set_config_option(session_id, key, value, timeout)
        if key == "mode" and not self.takes_mode:
            raise acp_client.ACPError("session/set_config_option failed: not now")
        self.settings[key] = value
        return {"configOptions": self._options()}

    def steer(self, session_id, text, timeout=30.0):
        self.calls.append(("steer", session_id, text))
        outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if outcome is True and self.is_open:
            self.held.append((chat_journal.now_ms(), text))
        if self.on_steer is not None:
            self.on_steer(text)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def reads(self) -> None:
        """The model takes its next step, and is given what was held."""
        held, self.held = self.held, []
        for at, text in held:
            self.model.append(text)
            self._writes({"role": "user", "steering": True, "timestamp": at, "content": [{"type": "text", "text": text}]})

    def _writes(self, message: dict) -> None:
        if self.folder is not None:
            with open(self.folder / "2026-01-01T00-00-00-000Z_sid-1.jsonl", "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "message", "id": f"n{len(self.calls)}", "message": message}) + "\n")

    def says(self, text, message_id="w2"):
        self.reads()
        self.fire({"sessionId": "sid-1", "update": {"sessionUpdate": "agent_message_chunk", "messageId": message_id,
                                                    "content": {"type": "text", "text": text}}})
        self._writes({"role": "assistant", "content": [{"type": "text", "text": text}]})

    def prompt(self, session_id, text, timeout=600.0):
        if not self.is_open:
            raise acp_client.ACPError(f"session/prompt failed: Resource not found: {session_id}")
        if self.noted(text):
            return acp_client.PromptResult(stopReason="end_turn")
        self.model.append(text)
        self.modes.append(self.settings["mode"])
        self._cancelled.clear()
        self.reads()
        self.turns = self.turns or [{"chunks": ["ok"]}]
        result = super().prompt(session_id, text, timeout)
        if self.fails is not None:
            failure, self.fails = self.fails, None
            raise failure
        return result

    def close_session(self, session_id, timeout=30.0):
        self.on_close()
        self.held, self.is_open = [], False
        return super().close_session(session_id, timeout)

    def resume_session(self, session_id, cwd, mcp_servers=None, timeout=60.0):
        self.calls.append(("resume_session", session_id))
        self.is_open = True
        self.settings["mode"] = "default"
        self.last_session_result = {**self._session_result, "configOptions": self._options()} if self.tells else {}
        return self.last_session_result

    def _ensure_process(self):
        super()._ensure_process()
        self.is_open = True

    def close(self, timeout=5.0):
        self.on_close()
        super().close(timeout)
        self.held = []


def start(tmp, client=None, **kw):
    client = client or Steered()
    client.folder = Path(tmp) / "sessions"
    return start_with_journal(tmp, client, **kw)


def steered_with(client) -> list[str]:
    return [c[2] for c in client.calls if c[0] == "steer"]


def at_work(tmp_path, client=None, **kw):
    """A turn of the operator runs. `gate` ends it."""
    gate = threading.Event()
    client = client or Steered(**kw)
    client.turns.insert(0, {"chunks": ["one "], "messageId": "w1", "gate": gate})
    sess = start(tmp_path, client)
    sess.prompt("Five files, red.", mode="queue", origin="operator", message_id=A, steer=True)
    assert wait_for(lambda: prompts(client) == ["Five files, red."] and "".join(sess._full_text) == "one ")
    return sess, client, gate


def send(sess, text, message_id, **kw):
    return sess.prompt(text, **{"mode": "queue", "origin": "operator", "message_id": message_id, "steer": True, **kw})


def row(sess, message_id) -> dict:
    return sess.message_op("delivery", message_id)["delivery"]


def row_of(tmp_path, message_id) -> str:
    """How it ended, as the ledger has it on disk."""
    rows = json.loads((tmp_path / "state" / delivery.FILENAME).read_text())["messages"]
    return next(r["reason"] for r in rows if r["id"] == message_id)


def said(tmp_path, message_id) -> list[dict]:
    """The lines of the message's entry."""
    return [x["data"] for x in lines(tmp_path, "entry") if x["key"] == f"msg:{message_id}"]


def settled(sess, client, gate):
    gate.set()
    assert sess.wait_idle(5)
    sess.close()


# ── it arrives ────────────────────────────────────────────────────────────


def test_it_goes_into_the_turn_that_runs(tmp_path):
    sess, client, gate = at_work(tmp_path)
    answer = send(sess, "Blue instead.", B)
    assert answer["ok"] and answer["delivery"] == {"state": "steering", "attempt": 1}
    assert wait_for(lambda: said(tmp_path, B))
    assert row(sess, B)["state"] == "handed_over"
    client.says("two")
    settled(sess, client, gate)
    assert prompts(client) == ["Five files, red."], "one turn"
    assert steered_with(client) == ["Blue instead."]
    accepted = [x for x in lines(tmp_path, "message") if x["id"] == B]
    assert [(x["status"], x["steering"], x["text"]) for x in accepted] == [("accepted", True, "Blue instead.")]
    begun, = lines(tmp_path, "turn_started")
    entry, = [x for x in lines(tmp_path, "entry") if x["key"] == f"msg:{B}"]
    assert entry["turn"] == begun["turn"]
    assert (entry["data"]["steered"], entry["data"]["role"], entry["data"]["message"]) == (True, "user", B)
    order = sorted(lines(tmp_path, "entry"), key=lambda x: x["ts"])
    assert [x["data"]["text"] for x in order] == ["Five files, red.", "one ", "Blue instead.", "two"], "where it arrived"
    assert user_texts(read_lines(sess.transcript_path)) == ["Five files, red.", "Blue instead."]


def test_sent_once_more_it_is_the_same_message(tmp_path):
    sess, client, gate = at_work(tmp_path)
    send(sess, "Blue.", B)
    assert wait_for(lambda: said(tmp_path, B))
    assert send(sess, "Blue.", B)["duplicate"] is True
    client.says("two")
    settled(sess, client, gate)
    again = start(tmp_path, Steered())
    late = send(again, "Blue.", B)
    assert late["duplicate"] is True and late["delivery"] == {"state": "ended", "attempt": 1, "reason": "answered"}
    again.close()
    assert steered_with(client) == ["Blue."]


def test_two_go_in_the_order_they_were_sent(tmp_path):
    first = threading.Event()
    sess, client, gate = at_work(tmp_path, on_steer=lambda text: text == "Blue." and first.wait(5))
    assert send(sess, "Blue.", B)["delivery"]["state"] == "steering"
    assert send(sess, "Green.", C)["delivery"]["state"] == "steering"
    time.sleep(0.05)
    assert steered_with(client) == ["Blue."], "one after the other"
    first.set()
    assert wait_for(lambda: said(tmp_path, C))
    client.says("two")
    settled(sess, client, gate)
    assert steered_with(client) == ["Blue.", "Green."] and prompts(client) == ["Five files, red."]


# ── the turn is over in that moment ───────────────────────────────────────


def test_the_agent_says_so_a_moment_after_the_end(tmp_path):
    """The recording: sent 40 ms before `end_turn`, answered 10 ms after it
    with `promptRequired`, and omp has kept nothing (22 of 22)."""
    wire = [r["msg"] for r in recorded("too-late.ndjson")]
    kinds = [m.get("method") or (m.get("result") or {}).get("stopReason") or m["result"]["outcome"] for m in wire]
    assert kinds.index("_session/steering") < kinds.index("end_turn") < kinds.index("promptRequired")
    gate = threading.Event()

    def ends_first(_text):
        gate.set()
        time.sleep(0.05)

    client = Steered(outcomes=[False], on_steer=ends_first)
    client.turns = [{"chunks": ["one "], "gate": gate}, {"chunks": ["zebra"]}]
    sess = start(tmp_path, client)
    send(sess, "Pelicans.", A)
    assert wait_for(lambda: "".join(sess._full_text) == "one ")
    send(sess, STEER, B)
    assert wait_for(lambda: prompts(client) == ["Pelicans.", STEER])
    assert sess.wait_idle(5)
    assert row(sess, B) == {"state": "ended", "attempt": 1, "reason": "answered"}
    sess.close()
    assert steered_with(client) == [STEER] and prompts(client) == ["Pelicans.", STEER], "once"
    entry, = said(tmp_path, B)
    assert "steered" not in entry, "a message like any other"
    assert [x["message"] for x in lines(tmp_path, "turn_started")] == [A, B]


@pytest.mark.parametrize("patience", [2.0, 0.01])
def test_ten_messages_at_the_very_end_are_ten_answers(tmp_path, monkeypatch, patience):
    """Whoever is first, the worker that ends the turn or the answer that no
    turn took it: every message is answered, once, in its order."""
    monkeypatch.setattr(acp_chat.ChatSession, "STEER_LAST_ANSWER_S", patience)
    client = Steered(outcomes=[False], on_steer=lambda _t: (gates[-1].set(), time.sleep(0.03)))
    gates: list = []
    sess = start(tmp_path, client)
    for n in range(10):
        gates.append(threading.Event())
        client.turns += [{"chunks": ["a"], "gate": gates[-1]}, {"chunks": ["b"]}]
        send(sess, f"work {n}", f"w-{n}")
        assert wait_for(lambda: prompts(client)[-1:] == [f"work {n}"])
        send(sess, f"late {n}", f"l-{n}")
        assert wait_for(lambda: prompts(client)[-1] == f"late {n}"), prompts(client)
        assert sess.wait_idle(5)
    sess.close()
    assert prompts(client) == [t for n in range(10) for t in (f"work {n}", f"late {n}")]
    assert sorted(steered_with(client)) == sorted(f"late {n}" for n in range(10))


def test_what_came_after_a_refused_one_stays_behind_it(tmp_path):
    sess, client, gate = at_work(tmp_path, outcomes=[False], on_steer=lambda _t: gate_now())
    gate_now = lambda: (gate.set(), time.sleep(0.05))  # noqa: E731
    client.turns += [{"chunks": ["b"]}, {"chunks": ["c"]}]
    send(sess, "Blue.", B)
    send(sess, "Green.", C)
    assert wait_for(lambda: len(prompts(client)) == 3) and sess.wait_idle(5)
    sess.close()
    assert prompts(client) == ["Five files, red.", "Blue.", "Green."]


def test_refused_because_the_agent_has_not_begun_it_is_asked_again(tmp_path):
    sess, client, gate = at_work(tmp_path, outcomes=[False, False, True])
    send(sess, "Blue.", B)
    assert wait_for(lambda: said(tmp_path, B))
    client.says("two")
    settled(sess, client, gate)
    assert steered_with(client) == ["Blue."] * 3 and prompts(client) == ["Five files, red."]
    assert len(said(tmp_path, B)) == 1


# ── what waits instead ────────────────────────────────────────────────────


@pytest.mark.parametrize("why", ["asked to wait", "the program cannot", "not a person", "no id"])
def test_it_waits_as_ever(tmp_path, why):
    sess, client, gate = at_work(tmp_path, can=why != "the program cannot")
    assert sess.state().get("steers") is (None if why == "the program cannot" else True)
    kw = {"asked to wait": {"steer": False}, "not a person": {"origin": "nudge"}, "no id": {"message_id": None}}.get(why, {})
    answer = sess.prompt("then sum up", **{"mode": "queue", "origin": "operator", "message_id": B, "steer": True, **kw})
    assert answer["queued"] is True
    settled(sess, client, gate)
    assert steered_with(client) == [] and prompts(client) == ["Five files, red.", "then sum up"]


def test_it_never_passes_a_message_that_waits(tmp_path):
    sess, client, gate = at_work(tmp_path)
    send(sess, "first in line", B, steer=False)
    assert send(sess, "and this", C)["queued"] is True
    settled(sess, client, gate)
    assert steered_with(client) == [] and prompts(client) == ["Five files, red.", "first in line", "and this"]


def test_a_turn_that_is_not_that_persons_takes_nothing(tmp_path):
    gate = threading.Event()
    client = Steered(turns=[{"chunks": ["x"], "gate": gate}])
    sess = start(tmp_path, client)
    sess.prompt("the task", origin="task")
    assert wait_for(lambda: prompts(client) == ["the task"])
    assert send(sess, "hello", A)["queued"] is True
    settled(sess, client, gate)
    assert steered_with(client) == [] and prompts(client) == ["the task", "hello"]


def test_an_open_question_is_not_ended_by_it(tmp_path):
    sess, client, gate = at_work(tmp_path)
    sess._elicitations["el-1"] = {"id": "el-1", "rpcId": 7, "message": "?", "schema": {}, "at": "", "planApproval": False}
    assert send(sess, "Blue.", B)["queued"] is True
    assert steered_with(client) == []
    client.respond = lambda *a: None
    settled(sess, client, gate)


def test_a_question_the_agent_withdrew_is_closed(tmp_path):
    sess, client, gate = at_work(tmp_path)
    client.respond = lambda *a: None
    sess._elicitations["el-1"] = {"id": "el-1", "rpcId": 7, "message": "?", "schema": {}, "at": "", "planApproval": False}
    sess._on_request_withdrawn(8)
    assert "el-1" in sess._elicitations
    sess._on_request_withdrawn(7)
    assert not sess._elicitations
    settled(sess, client, gate)


# ── arrived, and nothing came of it ───────────────────────────────────────


def test_a_stop_right_after_it_says_not_answered_and_sends_nothing(tmp_path):
    client = Steered(turns=[{"chunks": ["one "], "block": True, "stopReason": "cancelled"}])
    sess = start(tmp_path, client)
    send(sess, "Five files, red.", A)
    assert wait_for(lambda: "".join(sess._full_text) == "one ")
    send(sess, "Blue.", B)
    assert wait_for(lambda: said(tmp_path, B))
    sess.cancel()
    assert sess.wait_idle(5)
    assert row(sess, B) == {"state": "ended", "attempt": 1, "reason": "not_answered"}
    assert said(tmp_path, B)[-1]["unanswered"] is True
    assert prompts(client) == ["Five files, red."], "never by itself"
    # A person may: that is a turn of its own.
    client.turns.append({"chunks": ["ok"]})
    assert sess.prompt("Blue.", mode="queue", origin="operator", message_id=B)["delivery"]["attempt"] == 2
    assert sess.wait_idle(5)
    assert row(sess, B)["reason"] == "answered"
    sess.close()
    assert prompts(client) == ["Five files, red.", "Blue."]


def test_a_new_turn_does_not_take_it_over(tmp_path):
    """Its turn is over before the agent was given it: it waits, held by the
    Stop, and is not slipped into the next turn."""
    hold = threading.Event()
    client = Steered(turns=[{"chunks": ["one "], "block": True, "stopReason": "cancelled"}, {"chunks": ["b"]}, {"chunks": ["c"]}],
                     on_steer=lambda t: t == "Blue." and hold.wait(5))
    sess = start(tmp_path, client)
    send(sess, "Red.", A)
    assert wait_for(lambda: "".join(sess._full_text) == "one ")
    send(sess, "Blue.", B)
    send(sess, "Green.", C)
    assert wait_for(lambda: steered_with(client) == ["Blue."])
    sess.cancel()
    hold.set()
    assert sess.wait_idle(5)
    assert steered_with(client) == ["Blue."] and row(sess, C)["state"] == "queued"
    send(sess, "Go on.", D)
    assert wait_for(lambda: len(prompts(client)) == 3) and sess.wait_idle(5)
    sess.close()
    assert prompts(client) == ["Red.", "Green.", "Go on."]


# ── nothing of it is left with the agent ──────────────────────────────────


def stopped_after(tmp_path, *texts, on_close=lambda: None, **kw):
    """The operator's message runs, `texts` went into it unread, then Stop."""
    client = Steered(turns=[{"chunks": ["one "], "block": True, "stopReason": "cancelled"}], **kw)
    client.on_close = on_close
    sess = start(tmp_path, client)
    send(sess, "Red.", A)
    assert wait_for(lambda: "".join(sess._full_text) == "one ")
    for message_id, text in zip((B, C), texts):
        send(sess, text, message_id)
    assert wait_for(lambda: steered_with(client) == list(texts))
    sess.cancel(take_back=[], others=[])
    return sess, client


@pytest.mark.parametrize("can_close", [True, False])
def test_what_a_stop_left_unread_never_comes_with_a_later_message(tmp_path, can_close):
    """Measured, omp 18.14.2: it came behind the next message, as the newest."""
    said_before = []
    sess, client = stopped_after(tmp_path, "Delete the folder.", can_close=can_close,
                                 on_close=lambda: said_before.append(len(said(tmp_path, B)) > 1))
    assert sess.wait_idle(5)
    assert said_before[0] is False, "first the agent has it no more, then its end is said"
    assert ("resume_session", "sid-1") in client.calls, "open again at once, not with the next message"
    assert row(sess, B) == {"state": "ended", "attempt": 1, "reason": "not_answered"}
    assert ("close_session", "sid-1") in client.calls if can_close else client.closed
    send(sess, "Hello again.", C)
    assert wait_for(lambda: len(prompts(client)) == 2) and sess.wait_idle(5)
    assert row(sess, C)["reason"] == "answered" and sess.state()["sessionId"] == "sid-1"
    sess.close()
    assert client.model == ["Red.", "Hello again."]


def test_try_again_after_a_stop_gives_it_to_the_model_once(tmp_path):
    sess, client = stopped_after(tmp_path, "Blue.")
    assert sess.wait_idle(5)
    assert sess.prompt("Blue.", mode="queue", origin="operator", message_id=B)["delivery"]["attempt"] == 2
    assert sess.wait_idle(5)
    sess.close()
    assert client.model == ["Red.", "Blue."]


def test_whoever_writes_while_the_stop_is_at_work_is_answered(tmp_path):
    sess, client = stopped_after(tmp_path, "Blue.")
    send(sess, "Hello again.", C)
    assert wait_for(lambda: len(prompts(client)) == 2) and sess.wait_idle(5)
    assert row(sess, C)["reason"] == "answered"
    sess.close()
    assert client.model == ["Red.", "Hello again."]


def in_plan_mode(tmp_path, client):
    """Plan mode is on, a message steered and was not read, then Stop."""
    client.turns = [{"chunks": ["one "], "block": True, "stopReason": "cancelled"}]
    sess = start(tmp_path, client)
    assert sess.config("mode", "plan")["ok"] and sess.config("thinking", "high")["ok"]
    send(sess, "Red.", A)
    assert wait_for(lambda: "".join(sess._full_text) == "one ")
    send(sess, "Blue.", B)
    assert wait_for(lambda: said(tmp_path, B))
    return sess


def mode_shown(sess) -> str:
    return next(o["currentValue"] for o in sess.state()["configOptions"] if o["id"] == "mode")


@pytest.mark.parametrize("tells", [True, False])
def test_opened_again_the_session_has_what_was_chosen(tmp_path, tells):
    """The same process, the same session id, and its plan mode is off: the
    next message made the agent write (measured, omp 18.14.2)."""
    client = Steered()
    client.tells = tells
    sess = in_plan_mode(tmp_path, client)
    before = len(client.calls)
    sess.cancel()
    assert sess.wait_idle(5)
    since = client.calls[before:]
    assert ("resume_session", "sid-1") in since
    assert ("set_config_option", "sid-1", "mode", "plan") in since
    # What the agent has just said of itself is no memory; without its word it is set.
    assert (("set_config_option", "sid-1", "thinking", "high") in since) is not tells
    assert mode_shown(sess) == "plan"
    send(sess, "Hello again.", C)
    assert sess.wait_idle(5)
    sess.close()
    assert client.model == ["Red.", "Hello again."] and client.modes == ["plan", "plan"]


def test_a_mode_that_cannot_be_set_again_holds_the_message_back(tmp_path):
    client = Steered()
    sess = in_plan_mode(tmp_path, client)
    client.takes_mode = False
    sess.cancel()
    assert sess.wait_idle(5)
    send(sess, "Hello again.", C)
    assert sess.wait_idle(5)
    assert client.model == ["Red."], "never in the wrong mode"
    assert row(sess, C)["state"] == "lost" and mode_shown(sess) == "default"
    client.takes_mode = True
    sess.prompt("Hello again.", mode="queue", origin="operator", message_id=C)
    assert sess.wait_idle(5)
    sess.close()
    assert client.model == ["Red.", "Hello again."] and client.modes == ["plan", "plan"]


def test_a_turn_at_its_end_takes_none_any_more(tmp_path):
    """Its messages have their end before it has: one sent in between is no
    part of it."""
    sess, client, gate = at_work(tmp_path)
    send(sess, "Blue.", B)
    assert wait_for(lambda: said(tmp_path, B))
    answers = []
    client.on_close = lambda: answers.append(send(sess, "Green.", C))
    gate.set()
    assert wait_for(lambda: len(prompts(client)) == 2) and sess.wait_idle(5)
    sess.close()
    assert answers[0]["queued"] is True and row_of(tmp_path, B) == "not_answered"
    assert client.model == ["Five files, red.", "Green."] and steered_with(client) == ["Blue."]
    ends = {x["turn"]: x["n"] for x in lines(tmp_path, "turn_ended")}
    for entry in (x for x in lines(tmp_path, "entry") if x["key"] == f"msg:{B}"):
        assert entry["n"] < ends[entry["turn"]]


def test_a_long_record_holds_up_nobody(tmp_path, monkeypatch):
    """125 MB took 250 ms to read, under the lock every request needs. Only
    what the turn has added is read, and beside the lock."""
    folder = tmp_path / "sessions"
    folder.mkdir()
    before = json.dumps({"type": "message", "id": "old", "message": {"role": "user", "content": "x" * 1000}}) + "\n"
    (folder / "2026-01-01T00-00-00-000Z_sid-1.jsonl").write_text(before)
    sess, client, gate = at_work(tmp_path)
    real, seen = acp_chat._read_lines_from, []

    def reads(path, start, limit=None):
        if threading.current_thread() is sess._worker and limit is None:
            other = threading.Thread(target=lambda: seen.append((start, sess._lock.acquire(timeout=1) and not sess._lock.release())))
            other.start()
            other.join()
        return real(path, start, limit)

    monkeypatch.setattr(acp_chat, "_read_lines_from", reads)
    send(sess, "Blue.", B)
    assert wait_for(lambda: said(tmp_path, B))
    client.says("two")
    gate.set()
    assert sess.wait_idle(5)
    assert row(sess, B)["reason"] == "answered"
    sess.close()
    assert seen and set(seen) == {(len(before), True)}


def test_a_turn_that_broke_off_leaves_nothing_either(tmp_path):
    sess, client, gate = at_work(tmp_path, turns=[])
    client.fails = acp_client.ACPError("the model does not answer")
    send(sess, "Blue.", B)
    assert wait_for(lambda: said(tmp_path, B))
    gate.set()
    assert sess.wait_idle(5)
    assert row(sess, B)["reason"] == "not_answered" and said(tmp_path, B)[-1]["unanswered"] is True
    send(sess, "Hello again.", C)
    assert sess.wait_idle(5)
    sess.close()
    assert client.model == ["Five files, red.", "Hello again."]


def test_what_the_model_has_read_costs_no_session(tmp_path):
    sess, client, gate = at_work(tmp_path)
    send(sess, "Blue.", B)
    assert wait_for(lambda: said(tmp_path, B))
    client.says("two")
    gate.set()
    assert sess.wait_idle(5)
    assert row(sess, B)["reason"] == "answered"
    sess.close()
    assert not [c for c in client.calls if c[0] in ("close_session", "resume_session")], "and no time"


def test_read_and_then_stopped_it_is_over_like_the_message_before_it(tmp_path):
    """The model has it, so "try again" would give it a second time."""
    client = Steered(turns=[{"chunks": ["one "], "block": True, "stopReason": "cancelled"}])
    sess = start(tmp_path, client)
    send(sess, "Red.", A)
    assert wait_for(lambda: "".join(sess._full_text) == "one ")
    send(sess, "Blue.", B)
    assert wait_for(lambda: said(tmp_path, B))
    client.reads()
    sess.cancel()
    assert sess.wait_idle(5)
    assert row(sess, B) == {"state": "ended", "attempt": 1, "reason": "cancelled"}
    assert "unanswered" not in said(tmp_path, B)[-1]
    assert send(sess, "Blue.", B)["duplicate"] is True
    sess.close()
    assert client.model == ["Red.", "Blue."]


@pytest.mark.parametrize("arrives", [True, False])
def test_no_answer_until_the_turn_was_over_and_then_it_goes_out_once(tmp_path, monkeypatch, arrives):
    """Nobody knows whether the agent has it: it drops what it has, and the
    message is one like any other."""
    monkeypatch.setattr(acp_chat.ChatSession, "STEER_LAST_ANSWER_S", 0.05)
    late = threading.Event()
    sess, client, gate = at_work(tmp_path, outcomes=[arrives], on_steer=lambda _t: late.wait(5))
    send(sess, "Blue.", B)
    assert wait_for(lambda: steered_with(client))
    gate.set()
    assert wait_for(lambda: prompts(client)[1:] == ["Blue."]) and sess.wait_idle(5)
    late.set()
    time.sleep(0.05)
    send(sess, "Hello again.", C)
    assert sess.wait_idle(5)
    assert row(sess, B) == {"state": "ended", "attempt": 1, "reason": "answered"}
    sess.close()
    assert prompts(client) == client.model == ["Five files, red.", "Blue.", "Hello again."]
    assert user_texts(read_lines(sess.transcript_path)) == client.model


def test_a_session_that_does_not_open_again_opens_in_a_new_process(tmp_path):
    client = Steered(turns=[{"chunks": ["one "], "block": True, "stopReason": "cancelled"}])
    second = Steered()
    clients = [client, second]
    sess = make_session(tmp_path, client, journal=True)
    client.folder = second.folder = tmp_path / "sessions"
    sess._client_factory = lambda: clients.pop(0)
    sess.start()

    def refuses(*_a, **_k):
        raise acp_client.ACPError("not now")

    client.resume_session = client.load_session = refuses
    send(sess, "Red.", A)
    assert wait_for(lambda: "".join(sess._full_text) == "one ")
    send(sess, "Blue.", B)
    assert wait_for(lambda: said(tmp_path, B))
    sess.cancel()
    assert sess.wait_idle(5)
    assert client.closed and sess._client is second
    send(sess, "Hello again.", C)
    assert sess.wait_idle(5)
    assert sess.state()["sessionId"] == "sid-1"
    sess.close()
    assert (client.model, second.model) == (["Red."], ["Hello again."])


# ── after a Stop the model knows of it ────────────────────────────────────


def noted(client) -> list[int]:
    """Behind how many messages the model was told of a Stop."""
    return [n[0] for n in client.notes]


@pytest.mark.parametrize("steered", [True, False])
def test_the_model_hears_of_a_stop_before_the_next_message_and_once(tmp_path, steered):
    """A real model did what was stopped, the steering message first: nothing
    in its history says that the person had stopped it."""
    sess, client = stopped_after(tmp_path, *(["Blue."] if steered else []))
    assert sess.wait_idle(5)
    assert client.notes == [], "not at the Stop: that would make it longer"
    send(sess, "Hello again.", C)
    assert sess.wait_idle(5)
    send(sess, "And again.", D)
    assert sess.wait_idle(5)
    assert noted(client) == [1] and client.model == ["Red.", "Hello again.", "And again."]
    assert "called off" in client.notes[0][2]
    # The person never sees it, nowhere.
    assert "called off" not in sess.transcript_path.read_text()
    assert "called off" not in json.dumps(lines(tmp_path, "entry") + lines(tmp_path, "message"))
    sess.close()


def test_the_open_steps_of_the_stopped_work_are_given_up_with_it(tmp_path):
    """Else omp says "please continue working on these tasks" after the answer
    to the next message (measured)."""
    sess, client = stopped_after(tmp_path)
    assert sess.wait_idle(5)
    sess._set_commands([{"name": "todo"}, {"name": acp_chat.STOP_NOTE_COMMAND}])
    send(sess, "Hello again.", C)
    assert sess.wait_idle(5)
    sess.close()
    assert client.dropped == 0 and noted(client) == [1] and client.model == ["Red.", "Hello again."]


def test_no_note_where_nothing_was_stopped(tmp_path):
    sess, client, gate = at_work(tmp_path)
    gate.set()
    assert sess.wait_idle(5)
    send(sess, "Hello again.", C)
    assert sess.wait_idle(5)
    sess.close()
    assert client.notes == []


@pytest.mark.parametrize("killed, told", [("No running background jobs to cancel.", False), ("Cancelled 1 background job.", True)])
def test_a_stop_with_nothing_at_work_calls_nothing_off(tmp_path, killed, told):
    """The answer is there. Then a Stop concerns what works in the background,
    and where nothing does, what is done stays done."""
    sess, client, gate = at_work(tmp_path)
    gate.set()
    assert sess.wait_idle(5)
    asked = {"/jobs kill all": killed, "/jobs": acp_chat._JOBS_NONE}
    sess._jobs_command, real = "jobs", sess._ask_quietly
    sess._ask_quietly = lambda c, sid, command: asked[command] if command in asked else real(c, sid, command)
    sess._set_commands([{"name": n} for n in ("jobs", "todo", acp_chat.STOP_NOTE_COMMAND)])
    sess.cancel()
    assert sess.wait_idle(5)
    send(sess, "Hello again.", C)
    assert sess.wait_idle(5)
    sess.close()
    assert noted(client) == ([1] if told else []) and hasattr(client, "dropped") is told


def test_a_stop_while_a_finished_answer_is_filed_calls_nothing_off(tmp_path):
    sess, client, gate = at_work(tmp_path)
    real = sess._judge_turn
    sess._judge_turn = lambda *a, **k: (sess.cancel(), real(*a, **k))[1]
    gate.set()
    assert sess.wait_idle(5)
    sess._judge_turn = real
    send(sess, "Hello again.", C)
    assert sess.wait_idle(5)
    sess.close()
    assert client.notes == [] and client.model == ["Five files, red.", "Hello again."]


@pytest.mark.parametrize("confirmed, restart", [(True, False), (True, True), (False, True)])
def test_the_model_is_told_that_all_has_ended_only_when_that_is_confirmed(tmp_path, confirmed, restart):
    """Remembered with the Stop: after a restart nobody else knows it."""
    client = Steered(turns=[{"chunks": ["one "], "block": True, "stopReason": "cancelled"}])
    sess = start(tmp_path, client)
    sess._jobs_command = "jobs"
    sess._end_background_jobs = lambda: None if confirmed else "a helper still runs"
    sess._end_child = lambda: "it does not end"
    send(sess, "Red.", A)
    assert wait_for(lambda: "".join(sess._full_text) == "one ")
    sess.cancel()
    assert sess.wait_idle(5)
    assert sess.state()["lastStop"]["outcome"] == ("stopped" if confirmed else "incomplete")
    if restart:
        kill(sess)
        client = Steered()
        sess = start(tmp_path, client)
    send(sess, "Hello again.", C)
    assert sess.wait_idle(5)
    sess.close()
    assert ("have been ended" in client.notes[0][2]) is confirmed


@pytest.mark.parametrize("failure, told", [(acp_client.ACPError("refused"), 2), (acp_client.ACPTimeout("no answer"), 1)])
def test_a_message_that_did_not_reach_the_agent_did_not_tell_it_either(tmp_path, failure, told):
    sess, client = stopped_after(tmp_path)
    assert sess.wait_idle(5)
    client.keeps_notes, client.fails = False, failure
    for message_id, text in ((B, "First."), (C, "Second."), (D, "Third.")):
        send(sess, text, message_id)
        assert sess.wait_idle(5)
    sess.close()
    assert ["called off" in m for m in client.model[1:4]] == [True, told == 2, False]


def test_an_agent_that_does_not_offer_our_command_is_not_given_it_as_words(tmp_path):
    sess, client = stopped_after(tmp_path)
    assert sess.wait_idle(5)
    sess._set_commands([{"name": "usage"}])  # the extension did not load
    send(sess, "Hello again.", C)
    assert sess.wait_idle(5)
    sess.close()
    assert client.notes == [] and client.model[1] == acp_chat.stop_note(False) + "\n\nHello again."


@pytest.mark.parametrize("extension", [True, False])
def test_a_second_stop_while_the_model_is_told_does_not_lose_the_first(tmp_path, extension):
    """The message does not go out, so what stood in front of it did not either."""
    sess, client = stopped_after(tmp_path)
    assert sess.wait_idle(5)
    client.keeps_notes, real = extension, sess._tell_stop

    def tell(*args):
        out, sess._tell_stop = real(*args), real
        sess.cancel()
        return out

    sess._tell_stop = tell
    send(sess, "First.", B)
    assert sess.wait_idle(5)
    assert client.model == ["Red."]
    send(sess, "Second.", C)
    assert sess.wait_idle(5)
    send(sess, "Third.", D)
    assert sess.wait_idle(5)
    sess.close()
    assert len(client.notes) + sum("called off" in m for m in client.model) == 1
    assert client.model[1].endswith("Second.") and client.model[2] == "Third."


def test_each_stop_is_told(tmp_path):
    sess, client = stopped_after(tmp_path)
    assert sess.wait_idle(5)
    client.turns = [{"chunks": ["two "], "block": True, "stopReason": "cancelled"}]
    send(sess, "Green.", B)
    assert wait_for(lambda: "".join(sess._full_text) == "two ")
    sess.cancel()
    assert sess.wait_idle(5)
    send(sess, "Hello again.", C)
    assert sess.wait_idle(5)
    sess.close()
    assert noted(client) == [1, 2] and len({n[1] for n in client.notes}) == 2


@pytest.mark.parametrize("when", ["at once", "after the stop"])
def test_the_note_outlives_the_daemon(tmp_path, when):
    sess, client = stopped_after(tmp_path, "Blue.")
    if when == "after the stop":
        assert sess.wait_idle(5)
    kill(sess)
    later = Steered()
    again = start(tmp_path, later)
    send(again, "Hello again.", C)
    assert again.wait_idle(5)
    again.close()
    assert noted(later) == [0] and later.model == ["Hello again."]
    third = Steered()
    last = start(tmp_path, third)
    send(last, "And again.", D)
    assert last.wait_idle(5)
    last.close()
    assert third.notes == []


@pytest.mark.parametrize("why", ["no extension", "no answer"])
def test_without_the_extension_it_stands_before_the_text(tmp_path, monkeypatch, why):
    monkeypatch.setattr(acp_chat.ChatSession, "STOP_TOLD_S", 0.05)
    sess, client = stopped_after(tmp_path)
    client.keeps_notes, client.answers_notes = why != "no extension", False
    assert sess.wait_idle(5)
    send(sess, "/compact", B)  # behind the note it would be no command
    assert sess.wait_idle(5)
    send(sess, "Hello again.", C)
    assert sess.wait_idle(5)
    send(sess, "And again.", D)
    assert sess.wait_idle(5)
    sess.close()
    assert client.model[1] == "/compact" and client.model[3] == "And again."
    assert client.model[2] == acp_chat.stop_note(False) + "\n\nHello again."
    assert [x["data"]["text"] for x in lines(tmp_path, "entry") if x["key"] == f"msg:{C}"] == ["Hello again."]


def test_a_new_conversation_knows_nothing_of_it(tmp_path):
    sess, client = stopped_after(tmp_path)
    assert sess.wait_idle(5)
    assert sess.new_session()["ok"] and sess.wait_idle(5)
    send(sess, "Hello again.", C)
    assert sess.wait_idle(5)
    sess.close()
    assert client.notes == [] and client.model == ["Red.", "Hello again."]


def test_no_surface_offers_the_command_behind_the_note(tmp_path):
    client = Steered()
    sess = start(tmp_path, client)
    sess._set_commands([{"name": "compact"}, {"name": acp_chat.STOP_NOTE_COMMAND}])
    assert [c["name"] for c in sess.state()["commands"]] == ["compact"]
    sess.close()


# ── what it says ──────────────────────────────────────────────────────────

WORDS = json.loads((RECORDED / "words.json").read_text())


@pytest.mark.parametrize("text", WORDS["waits"])
def test_what_is_more_than_words_waits_for_a_turn_of_its_own(tmp_path, text):
    """There the agent runs the command, or reads the file along; steered, it
    is words to the model or refused (measured, omp 18.14.2)."""
    sess, client, gate = at_work(tmp_path)
    assert send(sess, text, B)["queued"] is True
    settled(sess, client, gate)
    assert steered_with(client) == [] and prompts(client) == ["Five files, red.", text]


@pytest.mark.parametrize("text", WORDS["steers"])
def test_plain_words_steer(text):
    assert acp_chat.steers_as_words(text)


def test_an_answer_that_is_no_yes_makes_it_a_message_like_any_other(tmp_path, monkeypatch):
    """omp 18.14.2 answers `failed` too. It is not asked twenty times."""
    real = acp_client.ACPClient(command=["true"])
    monkeypatch.setattr(real, "_request", lambda *a, **k: {"outcome": "failed", "reason": "cannot be queued"})
    sess, client, gate = at_work(tmp_path)
    monkeypatch.setattr(client, "steer", lambda sid, text, timeout=30.0: client.calls.append(("steer", sid, text)) or real.steer(sid, text))
    assert send(sess, "Blue.", B)["ok"]
    assert send(sess, "Green.", C)["ok"]
    assert wait_for(lambda: row(sess, B)["state"] == "queued"), "said while the turn still runs"
    settled(sess, client, gate)
    assert steered_with(client) == ["Blue."] and prompts(client) == ["Five files, red.", "Blue.", "Green."]


def test_a_stop_holds_the_second_one_that_was_not_given_yet(tmp_path):
    hold = threading.Event()
    client = Steered(on_steer=lambda t: t == "Blue." and hold.wait(5),
                     turns=[{"chunks": ["one "], "block": True, "stopReason": "cancelled"}])
    sess = start(tmp_path, client)
    send(sess, "Red.", A)
    assert wait_for(lambda: "".join(sess._full_text) == "one ")
    send(sess, "Blue.", B)
    send(sess, "Green.", C)
    assert wait_for(lambda: steered_with(client) == ["Blue."])
    sess.cancel(take_back=[], others=[])  # the lists of a surface that has not heard of them yet
    hold.set()
    assert sess.wait_idle(5)
    time.sleep(0.3)
    sess.close()
    assert client.model == ["Red."], "it went out by itself after the Stop"


def test_the_context_comes_with_one_the_turn_did_not_take(tmp_path):
    """Without it the agent takes up its own task a second time."""
    client = Steered(outcomes=[False], on_steer=lambda _t: (gate.set(), time.sleep(0.05)))
    gate = threading.Event()
    client.turns = [{"chunks": ["one "], "gate": gate}, {"chunks": ["b"]}]
    sess = start(tmp_path, client)
    send(sess, "Red.", A, context="[CTX]")
    assert wait_for(lambda: "".join(sess._full_text) == "one ")
    send(sess, "Blue.", B, context="[CTX]")
    assert wait_for(lambda: len(prompts(client)) == 2) and sess.wait_idle(5)
    sess.close()
    assert prompts(client) == ["[CTX]\n\nRed.", "[CTX]\n\nBlue."] and steered_with(client) == ["Blue."]


def test_a_stop_while_the_agent_refuses_holds_it(tmp_path):
    client = Steered(outcomes=[False], turns=[{"chunks": ["one "], "block": True, "stopReason": "cancelled"}])
    sess = start(tmp_path, client)
    send(sess, "Red.", A)
    assert wait_for(lambda: "".join(sess._full_text) == "one ")
    send(sess, "Blue.", B)
    assert wait_for(lambda: len(steered_with(client)) >= 2)
    assert row(sess, B)["state"] == "steering"
    sess.cancel(take_back=[], others=[])
    assert sess.wait_idle(5)
    time.sleep(0.3)
    sess.close()
    assert prompts(client) == ["Red."], "it went out by itself after the Stop"


# ── a restart ─────────────────────────────────────────────────────────────


def record(tmp_path, name: str, *, at: int, words: dict | None = None) -> None:
    """omp's own file of the session, as recorded, its times moved so that the
    first message that steers came at `at`."""
    rows = recorded(name)
    steers = [r["message"]["timestamp"] for r in rows if r.get("message", {}).get("steering")]
    move = at - steers[0] if steers else 0
    for r in rows:
        if "message" in r:
            r["message"]["timestamp"] += move
            for b in r["message"]["content"]:
                b["text"] = (words or {}).get(b.get("text"), b.get("text")) if "text" in b else None
                if b["text"] is None:
                    del b["text"]
    (tmp_path / "sessions" / "2026-01-01T00-00-00-000Z_sid-1.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))


def killed_after_sending(tmp_path, *, answered: bool, texts=((B, STEER),)):
    """The daemon dies when the message is out: before the agent's answer was
    read, or right after it. Returns a time when it was out (ms): what omp
    records of it is written later."""
    hold = threading.Event()
    sess, client, gate = at_work(tmp_path, on_steer=None if answered else lambda _t: hold.wait(5))
    for message_id, text in texts:
        send(sess, text, message_id)
    assert wait_for(lambda: all(said(tmp_path, m) for m, _ in texts) if answered else steered_with(client))
    sent = chat_journal.now_ms()
    sess._journal.do("write_open")
    kill(sess)
    hold.set()
    gate.set()
    return sent


def after_the_restart(tmp_path):
    client = Steered()
    sess = start(tmp_path, client)
    time.sleep(0.05)
    assert prompts(client) == [] and steered_with(client) == [], "nothing goes out by itself"
    return sess, client


@pytest.mark.parametrize("answered", [True, False])
def test_the_agents_record_has_it_so_it_is_never_sent_again(tmp_path, answered):
    record(tmp_path, "record-has-it.jsonl", at=killed_after_sending(tmp_path, answered=answered) + 1000)
    sess, client = after_the_restart(tmp_path)
    assert row(sess, B) == {"state": "ended", "attempt": 1, "reason": "not_answered"}
    last = said(tmp_path, B)[-1]
    assert (last["steered"], last["unanswered"], last["text"]) == (True, True, STEER)
    assert not [x for x in lines(tmp_path, "message") if x["status"] == "lost"]
    sess.close()


@pytest.mark.parametrize("answered", [True, False])
def test_the_agents_record_has_it_not_so_it_is_said_and_can_go_again(tmp_path, answered):
    killed_after_sending(tmp_path, answered=answered)
    record(tmp_path, "record-has-it-not.jsonl", at=0)
    sess, client = after_the_restart(tmp_path)
    if answered:  # it said that it has it, and the chat shows it there
        assert row(sess, B) == {"state": "ended", "attempt": 1, "reason": "not_answered"}
        assert said(tmp_path, B)[-1]["unanswered"] is True
    else:
        assert row(sess, B) == {"state": "lost", "attempt": 1, "reason": "restarted"}
        assert [x["status"] for x in lines(tmp_path, "message") if x["id"] == B] == ["accepted", "lost"]
    again = sess.prompt(STEER, mode="queue", origin="operator", message_id=B)
    assert again["delivery"]["attempt"] == 2 and "duplicate" not in again
    assert sess.wait_idle(5)
    sess.close()
    assert prompts(client) == [STEER]


def test_the_agents_record_is_found_in_a_folder_of_its_own(tmp_path):
    """omp and MC do not name every folder alike."""
    record(tmp_path, "record-has-it.jsonl", at=killed_after_sending(tmp_path, answered=False) + 1000)
    own = next((tmp_path / "sessions").glob("*_sid-1.jsonl"))
    (tmp_path / "-elsewhere").mkdir()
    own.rename(tmp_path / "-elsewhere" / own.name)
    sess, _ = after_the_restart(tmp_path)
    assert row(sess, B)["reason"] == "not_answered"
    sess.close()


def test_what_the_agent_went_on_with_by_itself_is_answered(tmp_path):
    at = killed_after_sending(tmp_path, answered=True)
    record(tmp_path, "record-two.jsonl", at=at + 5, words={"Add the word alpha.": STEER})
    sess, _ = after_the_restart(tmp_path)
    assert row(sess, B)["reason"] == "answered" and "unanswered" not in said(tmp_path, B)[-1]
    sess.close()


@pytest.mark.parametrize("name, state", [("record-has-it.jsonl", "ended"), ("record-has-it-not.jsonl", "lost")])
def test_a_chat_nobody_has_open_can_say_it_too(tmp_path, name, state):
    """A further chat opens only with its next message; "try again" asks before."""
    before = killed_after_sending(tmp_path, answered=False)
    record(tmp_path, name, at=before + 1000)
    closed = make_session(tmp_path, Steered(), journal=True)
    assert closed.closed_message_op("delivery", B)["delivery"]["state"] == state


def test_while_the_last_process_may_still_work_nobody_says_anything(tmp_path):
    before = killed_after_sending(tmp_path, answered=False)
    closed = make_session(tmp_path, Steered(), journal=True)
    closed._session_lock.free = lambda _session: False
    assert closed.closed_message_op("delivery", B)["delivery"]["state"] == "steering"
    record(tmp_path, "record-has-it.jsonl", at=before + 1000)
    closed._session_lock.free = lambda _session: True
    assert closed.closed_message_op("delivery", B)["delivery"]["reason"] == "not_answered"


def test_never_given_to_the_agent_it_is_lost_and_not_unknown(tmp_path):
    """The one before it hangs."""
    killed_after_sending(tmp_path, answered=False, texts=((B, STEER), (C, "Green.")))
    record(tmp_path, "record-has-it.jsonl", at=chat_journal.now_ms())
    sess, _ = after_the_restart(tmp_path)
    assert row(sess, C) == {"state": "lost", "attempt": 1, "reason": "restarted"}
    assert row(sess, B)["reason"] == "not_answered"
    sess.close()


def test_the_process_ends_while_nobody_knows(tmp_path):
    """The daemon lives, the agent's process is gone: its record tells."""
    for name, state in (("record-has-it.jsonl", "ended"), ("record-has-it-not.jsonl", "lost")):
        folder = tmp_path / state
        folder.mkdir()
        gone = [None]
        client = Steered(outcomes=[acp_client.ACPError("no answer to _session/steering: the process ended")])
        gate = threading.Event()
        client.turns = [{"chunks": ["one "], "gate": gate, "raise": acp_client.ACPError("no answer: the process ended")}]
        client._proc = type("P", (), {"poll": lambda self: gone[0]})()
        sess = start(folder, client)
        sess._session_lock = None
        send(sess, "Red.", A)
        assert wait_for(lambda: "".join(sess._full_text) == "one ")
        send(sess, STEER, B)
        assert wait_for(lambda: sess._steers and sess._steers[0]["phase"] == "open")
        assert row(sess, B)["state"] == "steering", "not known yet, and said so"
        record(folder, name, at=chat_journal.now_ms())
        gone[0] = 1
        gate.set()
        assert sess.wait_idle(10)
        assert row(sess, B)["state"] == state
        assert STEER not in prompts(client)
        sess.close()


# ── the record, word by word ──────────────────────────────────────────────


def record_lines(name):
    return (RECORDED / name).read_text().splitlines()


def test_the_same_words_twice_are_counted():
    rows = [json.loads(x) for x in record_lines("record-two.jsonl")]
    times = [r["message"]["timestamp"] for r in rows if r.get("message", {}).get("steering")]
    for r in rows:
        if r.get("message", {}).get("steering"):
            r["message"]["content"][0]["text"] = "Go on."
    both = [json.dumps(r) for r in rows]
    one = [json.dumps(r) for r in rows if r.get("message", {}).get("timestamp") != times[1]]
    asked = [{"digest": delivery.digest_of("Go on."), "at": times[0] - 3}] * 2
    assert delivery.steers_in(both, asked) == [True, True]
    assert delivery.steers_in(one, asked) == [True, None]
    late = [{"digest": delivery.digest_of("Go on."), "at": times[1] + 1}]
    assert delivery.steers_in(both, late) == [None], "an earlier message with the same words is another one"


def test_a_thought_that_broke_off_is_no_answer():
    asked = [{"digest": delivery.digest_of(STEER), "at": 0}]
    assert delivery.steers_in(record_lines("record-broken-off.jsonl"), asked) == [False]


def test_an_older_daemon_reads_the_states(tmp_path):
    """The image can be set back: what steers is `handed_over` on disk."""
    killed_after_sending(tmp_path, answered=False)
    rows = json.loads((tmp_path / "state" / delivery.FILENAME).read_text())["messages"]
    assert {r["id"]: r["state"] for r in rows}[B] == "handed_over"


# ── the wire ──────────────────────────────────────────────────────────────


def test_what_the_agent_says_it_can(monkeypatch):
    client = acp_client.ACPClient(command=["true"])
    answers = iter([{"_meta": {"steering": {"supported": True}}}, {}, {"_meta": {"steering": {"supported": "yes"}}}])
    monkeypatch.setattr(client, "_request", lambda *a, **k: next(answers))
    seen = []
    for _ in range(3):
        client.initialize()
        seen.append(client.can_steer)
    assert seen == [True, False, False]


def test_the_two_answers_as_recorded(monkeypatch):
    client = acp_client.ACPClient(command=["true"])
    for name, took in (("command-to-the-background.ndjson", True), ("too-late.ndjson", False)):
        rows = [r["msg"] for r in recorded(name)]
        asked = next(m for m in rows if m.get("method") == "_session/steering")
        answer = next(m["result"] for m in rows if m.get("id") == asked["id"] and "result" in m)
        sent = []
        monkeypatch.setattr(client, "_request", lambda method, params, timeout: sent.append((method, params)) or answer)
        assert client.steer("sid-1", asked["params"]["prompt"][0]["text"]) is took
        assert sent == [(asked["method"], asked["params"])]


def test_only_injected_is_a_yes_and_only_silence_is_unknown(monkeypatch):
    client = acp_client.ACPClient(command=["true"])

    def answers(what):
        def request(*a, **k):
            if isinstance(what, Exception):
                raise what
            return what
        monkeypatch.setattr(client, "_request", request)

    answers(acp_client.ACPRefused("_session/steering failed: method not handled"))
    with pytest.raises(acp_client.ACPRefused):
        client.steer("s", "x")
    for no in ({}, {"outcome": "later"}, {"outcome": "failed", "reason": 'Extension command "/x" cannot be queued.'}):
        answers(no)
        with pytest.raises(acp_client.ACPRefused):
            client.steer("s", "x")
    answers(acp_client.ACPTimeout("no response"))
    with pytest.raises(acp_client.ACPTimeout):
        client.steer("s", "x")


# ── the journal ───────────────────────────────────────────────────────────


def mapped(tmp_path):
    clock = [1_000_000]
    journal = chat_journal.ChatJournal(tmp_path, "sid-1", clock=lambda: clock[0])
    mapper = JournalMapper(journal, open_interval_ms=0)
    mapper.turn_started("Run the tests.", message_id=A, origin="operator")
    return mapper, clock


def written(tmp_path, key):
    return [x for x in chat_journal.read_lines(tmp_path / "sid-1.jsonl") if x.get("key", "").startswith(key)]


def test_a_command_sent_to_the_background_is_not_done(tmp_path):
    mapper, clock = mapped(tmp_path)
    states = []
    for r in recorded("command-to-the-background.ndjson"):
        clock[0] = 1_000_000 + int(r["t"] * 1000)
        msg = r["msg"]
        if msg.get("method") == "session/update":
            mapper.update(msg["params"])
            step = mapper.prompt["tools"].get("call_e3140d0a06d0becb875e4713")
            if step and (not states or states[-1] != (step["data"]["status"], step["data"].get("background"))):
                states.append((step["data"]["status"], step["data"].get("background")))
    assert states == [("running", None), ("running", True), ("done", None)]
    last = written(tmp_path, "tool:")
    step = [x["data"] for x in last if x["data"]["call"].endswith("4713")]
    assert not [d for d in step if d["status"] == "done" and "Backgrounded" in d["result"]]
    assert step[-1]["status"] == "done"


def test_its_turn_ends_before_the_command_does(tmp_path):
    mapper, _ = mapped(tmp_path)
    for r in recorded("command-to-the-background.ndjson"):
        if r["t"] < 18 and r["msg"].get("method") == "session/update":
            mapper.update(r["msg"]["params"])
    mapper.turn_ended("completed")
    last = written(tmp_path, "tool:")[-1]["data"]
    assert (last["status"], last["background"]) == ("unfinished", True)


def report(mapper, native, role, text="", **more):
    mapper.report({"type": "message", "session": "sid-1", "run": "r-1", "id": native, "role": role, "text": text, **more})


def chunk(mapper, wire_id, text):
    mapper.update({"update": {"sessionUpdate": "agent_message_chunk", "messageId": wire_id, "content": {"type": "text", "text": text}}})


@pytest.mark.parametrize("answered", [None, False, True])
def test_a_restart_after_its_turn_was_over_still_says_what_became_of_it(tmp_path, answered):
    """Nobody but the agent's record knows, and no turn is open to say it in:
    it stands in the one it was sent into, never in a later one."""
    mapper, _ = mapped(tmp_path)
    turn = mapper.prompt["id"]
    mapper.message_accepted(B, STEER, origin="operator", steering=True)
    mapper.turn_ended("completed")
    mapper.journal.close()
    after = JournalMapper(chat_journal.ChatJournal(tmp_path, "sid-1"), steers_in=lambda _session, asked: [answered] * len(asked))
    after.restore()
    after.interrupt("next_start")
    after.journal.close()
    entries = written(tmp_path, f"msg:{B}")
    if answered is None:
        rows = [x["status"] for x in chat_journal.read_lines(tmp_path / "sid-1.jsonl") if x["type"] == "message" and x["id"] == B]
        assert entries == [] and rows == ["accepted", "lost"]
    else:
        assert [(x["turn"], x["data"].get("unanswered")) for x in entries] == [(turn, None if answered else True)]


def test_the_report_of_it_names_that_message_and_not_the_first(tmp_path):
    mapper, _ = mapped(tmp_path)
    report(mapper, "n1", "user", "Run the tests.")
    chunk(mapper, "w1", "I be")
    mapper.message_accepted(B, STEER, origin="operator", steering=True)
    report(mapper, "n9", "user", STEER, steering=True)  # faster than the agent's answer
    mapper.message_steered(B)
    chunk(mapper, "w1", "gin.")
    assert mapper.steers_ended() == {B: False}, "that was the text it was at when it came"
    refs = [(x["native_ref"], x["keys"]) for x in chat_journal.read_lines(tmp_path / "sid-1.jsonl") if x["type"] == "ref"]
    assert refs == [("n1", [f"msg:{A}"]), ("n9", [f"msg:{B}"])]
    assert len(written(tmp_path, f"msg:{B}")) == 2


def test_answered_is_what_comes_after_the_agent_has_read_it(tmp_path):
    mapper, _ = mapped(tmp_path)
    report(mapper, "n1", "user", "Run the tests.")
    chunk(mapper, "w1", "I begin.")
    mapper.message_accepted(B, STEER, origin="operator", steering=True)
    mapper.message_steered(B)
    report(mapper, "n2", "assistant", "I begin.")
    report(mapper, "n3", "user", STEER, steering=True)
    chunk(mapper, "w2", "Zebra.")
    assert mapper.steers_ended() == {B: True}
    assert len(written(tmp_path, f"msg:{B}")) == 1


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))


@pytest.mark.parametrize("how", ["timeout", "not offered"])
def test_background_work_that_ends_with_the_process_is_told(tmp_path, how):
    """The reply is there, only a command in the background runs; /jobs does
    not say, so the Stop ends the agent's process, and the command with it."""
    sess, client, gate = at_work(tmp_path)
    gate.set()
    assert sess.wait_idle(5)
    sess._jobs_command, real = "jobs", sess._ask_quietly

    def ask(c, sid, command):
        if command.startswith("/jobs"):
            raise acp_client.ACPTimeout("no answer")
        return real(c, sid, command)

    sess._ask_quietly, client.end_hard, sess._end_child = ask, lambda: None, lambda: None
    sess._set_commands([{"name": n} for n in (("jobs",) if how == "timeout" else ()) + (acp_chat.STOP_NOTE_COMMAND,)])
    sess.cancel()
    assert sess.wait_idle(10) and sess.state()["lastStop"]["via"] == acp_chat.STOP_VIA_PROCESS
    send(sess, "Hello again.", C)
    assert sess.wait_idle(5)
    sess.close()
    assert client.notes or any("called off" in m for m in client.model)


def test_a_turn_that_ran_out_of_time_is_no_stop_to_tell(tmp_path):
    """The process is ended for it, and nobody has pressed Stop."""
    sess, client, gate = at_work(tmp_path)
    gate.set()
    assert sess.wait_idle(5)
    sess._jobs_command, sess._end_child = "jobs", lambda: None
    sess._end_background_jobs = lambda: "it does not say"
    assert sess._settle_stop(time_is_up=True)["via"] == acp_chat.STOP_VIA_PROCESS
    assert sess._stop_to_tell() is None
    sess.close()


def test_a_stop_before_the_agent_got_anything_calls_nothing_off(tmp_path):
    """Right after a restart its commands are not known yet, so a Stop ends the
    process. It was given nothing: nothing ran (5 of 5 false notes, omp 18.14.2)."""
    sess = start(tmp_path)
    sess._jobs_command, sess._end_child = "jobs", lambda: None
    sess._set_commands([])
    sess.cancel()
    assert sess.wait_idle(10) and sess.state()["lastStop"]["via"] == acp_chat.STOP_VIA_PROCESS
    assert sess._stop_to_tell() is None
    sess.close()


@pytest.mark.parametrize("listing", ["timeout", "something odd"])
def test_the_agent_said_nothing_ran_so_nothing_is_called_off(tmp_path, listing):
    """`kill all` answers that no job runs, only the list after it fails."""
    sess, client, gate = at_work(tmp_path)
    gate.set()
    assert sess.wait_idle(5)
    sess._jobs_command, real = "jobs", sess._ask_quietly

    def ask(c, sid, command):
        if command == "/jobs kill all":
            return acp_chat._JOBS_NOT_RUNNING + "."
        if command.startswith("/jobs"):
            if listing == "timeout":
                raise acp_client.ACPTimeout("no answer")
            return listing
        return real(c, sid, command)

    sess._ask_quietly, client.end_hard, sess._end_child = ask, lambda: None, lambda: None
    sess._set_commands([{"name": n} for n in ("jobs", acp_chat.STOP_NOTE_COMMAND)])
    sess.cancel()
    assert sess.wait_idle(10) and sess.state()["lastStop"]["via"] == acp_chat.STOP_VIA_PROCESS
    assert sess._stop_to_tell() is None
    sess.close()


def test_a_stop_over_a_hanging_opening_calls_nothing_off(tmp_path):
    """`/new` on the process that serves hangs and Stop ends that process: the
    conversation it had is done, and stays."""
    sess, client, gate = at_work(tmp_path)
    gate.set()
    assert sess.wait_idle(5)
    opened = threading.Event()
    opened.set()
    sess._jobs_command, sess._stop_requested = "jobs", True
    sess._hung = {"done": opened, "problem": None, "opening": True}
    assert sess._settle_stop()["via"] == acp_chat.STOP_VIA_PROCESS
    assert sess._stop_to_tell() is None
    sess.close()


def test_a_stop_that_found_nothing_does_not_hide_a_later_one(tmp_path):
    """"Nothing runs" is true of the Stop it was said to, not of the next one,
    when a command has been started since."""
    sess, client, gate = at_work(tmp_path)
    gate.set()
    assert sess.wait_idle(5)
    sess._jobs_command, real, silent = "jobs", sess._ask_quietly, []

    def ask(c, sid, command):
        if command.startswith("/jobs"):
            if silent:
                raise acp_client.ACPTimeout("no answer")
            return acp_chat._JOBS_NOT_RUNNING + "." if "kill" in command else acp_chat._JOBS_NONE
        return real(c, sid, command)

    sess._ask_quietly, client.end_hard, sess._end_child = ask, lambda: None, lambda: None
    sess._set_commands([{"name": n} for n in ("jobs", acp_chat.STOP_NOTE_COMMAND)])
    sess.cancel()
    assert sess.wait_idle(10) and sess.state()["lastStop"]["via"] == acp_chat.STOP_VIA_JOBS
    assert sess._stop_to_tell() is None
    send(sess, "Start something in the background.", C)
    assert sess.wait_idle(5)
    silent.append(1)
    sess.cancel()
    assert sess.wait_idle(10) and sess.state()["lastStop"]["via"] == acp_chat.STOP_VIA_PROCESS
    assert sess._stop_to_tell() is not None
    sess.close()
