#!/usr/bin/env python3
"""No clock cancels a reply that still works; one that hangs ends by itself.

Time is artificial: the chat reads `clock`, and the fake agent moves it on
while it asks the chat how long it may still be silent. Nothing here waits.
"""
from __future__ import annotations

import os
import re
import signal
import sys
import threading
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))

import acp_chat  # noqa: E402
import acp_chat_pool  # noqa: E402
import acp_client  # noqa: E402
from test_acp_chat import FakeClient, SESSION_RESULT, make_session, read_lines  # noqa: E402
from test_acp_chat_interrupted import cards, wait_for  # noqa: E402
from test_acp_chat_stop_jobs import Chat, _freeze, _lives, _notices, _short_waits  # noqa: E402,F401

HOUR = 3600.0


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Agent(FakeClient):
    """A prompt plays `script`: numbers are silent seconds, dicts are updates,
    callables are whatever happens in between."""

    def __init__(self, clock, *script):
        super().__init__(session_result=SESSION_RESULT)
        self.clock, self.script = clock, list(script)

    def prompt(self, session_id, text, timeout=600.0):
        if self.noted(text):
            return acp_client.PromptResult(stopReason="end_turn")
        self.calls.append(("prompt", session_id, text))
        started = self.clock.now
        script, self.script = self.script, []
        for step in script:
            if callable(step):
                step()
            elif isinstance(step, dict):
                self.fire({"sessionId": session_id, "update": step})
            else:
                until = self.clock.now + step
                while self.clock.now < until:
                    left = timeout() if callable(timeout) else started + timeout - self.clock.now
                    if left <= 0:
                        raise acp_client.ACPTimeout("no response for session/prompt")
                    self.clock.now += min(left, until - self.clock.now)
        return acp_client.PromptResult(stopReason="end_turn")


def said(text):
    return {"sessionUpdate": "agent_message_chunk", "messageId": "m1",
            "content": {"type": "text", "text": text}}


def called(call="t1"):
    return {"sessionUpdate": "tool_call", "toolCallId": call, "title": "run", "kind": "execute",
            "status": "pending", "rawInput": {"command": "make test"}}


def done(call="t1", status="completed"):
    return {"sessionUpdate": "tool_call_update", "toolCallId": call, "status": status}


def session(tmp_path, clock, client, **kw):
    sess = make_session(tmp_path, client, **kw)
    sess._now = clock
    sess.start()
    return sess


def turn(sess, text="go"):
    sess.prompt(text, origin="operator")
    assert sess.wait_idle(10)


def codes(sess):
    return [c["data"]["code"] for c in cards(sess.transcript_path)]


def cancels(client):
    return [c[0] for c in client.calls].count("cancel")


def replies(sess):
    out = []
    for line in read_lines(sess.transcript_path):
        message = line.get("message") or {}
        if line.get("type") == "message" and message.get("role") == "assistant":
            out += [b.get("text") for b in message["content"] if b.get("type") == "text"]
    return "".join(out)


def test_a_reply_that_keeps_coming_is_never_cut_off(tmp_path):
    clock = Clock()
    client = Agent(clock, *[s for _ in range(20) for s in (said("more "), HOUR / 2)])
    sess = session(tmp_path, clock, client)
    turn(sess)
    assert clock.now - 1000 == 10 * HOUR
    assert (codes(sess), cancels(client)) == ([], 0)
    sess.close()


def test_a_tool_that_is_silent_for_hours_is_not_cut_off(tmp_path):
    clock = Clock()
    client = Agent(clock, called(), 5 * HOUR, done(), 600, said("green"))
    sess = session(tmp_path, clock, client)
    turn(sess)
    assert (codes(sess), cancels(client)) == ([], 0)
    assert replies(sess) == "green"
    sess.close()


@pytest.mark.parametrize("status", ["completed", "failed", "error", "cancelled"])
def test_silence_after_the_tool_has_ended_counts_again(tmp_path, status):
    clock = Clock()
    client = Agent(clock, called(), 2 * HOUR, done(status=status), 5 * HOUR)
    sess = session(tmp_path, clock, client)
    turn(sess)
    assert codes(sess) == ["agent_silent"]
    assert clock.now - 1000 == pytest.approx(2 * HOUR + acp_chat.QUIET_LIMIT_S, abs=10)
    sess.close()


@pytest.mark.parametrize("answers", [True, False])
def test_a_long_tool_is_waited_for_only_while_the_agent_answers(tmp_path, monkeypatch, answers):
    clock = Clock()
    client = Agent(clock, called(), 5 * HOUR, done(), said("green"))
    asked: list = []
    def ask():
        asked.append(clock.now)
        heard = threading.Event()
        if answers:
            heard.set()
        return heard

    client.answers = ask
    monkeypatch.setattr(acp_chat, "STOP_ANSWER_S", 0.01)
    sess = session(tmp_path, clock, client)
    turn(sess)
    assert asked and asked[0] - 1000 == pytest.approx(acp_chat.QUIET_LIMIT_S, abs=10)
    assert codes(sess) == ([] if answers else ["agent_silent"])
    assert len(asked) == 3, "now and then when it answers, three times when it does not"
    sess.close()


@pytest.mark.parametrize("journal", [False, True])
def test_one_that_hangs_ends_by_itself_and_says_so(tmp_path, journal):
    clock = Clock()
    client = Agent(clock, said("so far "), 50 * HOUR)
    sess = session(tmp_path, clock, client, journal=journal)
    turn(sess)
    assert clock.now - 1000 == pytest.approx(acp_chat.QUIET_LIMIT_S, abs=10)
    assert cancels(client) == 1, "the agent is told to stop, journal or not"
    found = cards(sess.transcript_path)
    assert [c["data"]["code"] for c in found] == ["agent_silent"]
    assert "no sign of life" in found[0]["content"]
    assert replies(sess) == "so far "
    client.script = [said("again")]
    turn(sess, "next")
    assert codes(sess) == ["agent_silent"] and replies(sess).endswith("again")
    sess.close()


def test_a_question_that_waits_for_a_person_is_no_hanging(tmp_path):
    clock = Clock()
    client = Agent(clock)
    sess = session(tmp_path, clock, client)
    asks = {"toolCall": {"toolCallId": "t9", "title": "rm", "kind": "execute"},
            "options": [{"optionId": "allow_once", "name": "Allow", "kind": "allow_once"}]}
    client.script = [lambda: sess._on_permission_request(7, asks), 23 * HOUR, said("kept")]
    turn(sess)
    assert (codes(sess), cancels(client)) == ([], 0)
    sess.close()


QUESTION = {"type": "object", "properties": {"value": {"type": "string"}}}


@pytest.mark.parametrize("journal", [False, True])
def test_a_question_holds_the_turn_for_a_day_and_no_longer(tmp_path, journal):
    clock = Clock()
    client = Agent(clock)
    sess = session(tmp_path, clock, client, journal=journal)
    client.script = [lambda: sess._ask_question(7, "which?", QUESTION), 720 * HOUR]
    turn(sess)
    assert clock.now - 1000 == pytest.approx(24 * HOUR, abs=10)
    found = cards(sess.transcript_path)
    assert [c["data"]["code"] for c in found] == ["question_unanswered"]
    assert "unanswered for a day" in found[0]["content"]
    assert cancels(client) == 1
    state = sess.state()
    assert (state["busy"], state["current"], state["queue"], state["elicitations"]) == (False, None, [], []), \
        "nothing left that would keep the chat's computer on"
    assert sess.answer("el-gone", "cancel")["error"] == "not_pending"
    sess.close()


def test_the_day_counts_from_the_question(tmp_path):
    clock = Clock()
    client = Agent(clock)
    sess = session(tmp_path, clock, client)
    working = [s for _ in range(20) for s in (said("on it "), HOUR)]
    client.script = [*working, lambda: sess._ask_question(7, "which?", QUESTION), 23 * HOUR, said("thanks")]
    turn(sess)
    assert codes(sess) == []
    sess.close()


def test_a_question_the_agent_asked_by_itself_ends_too(tmp_path):
    clock = Clock()
    client = Agent(clock)
    sess = session(tmp_path, clock, client)
    sess._ask_question(7, "which?", QUESTION)
    (asked, entry), = sess._elicitations.items()
    clock_of_it = entry["timer"]
    assert clock_of_it.interval == acp_chat.QUESTION_OPEN_S and clock_of_it.daemon and clock_of_it.is_alive()
    sess._question_left_open(asked)
    assert sess.state()["elicitations"] == [] and codes(sess) == ["question_unanswered"]
    assert cancels(client) == 1
    sess._question_left_open(asked)
    assert codes(sess) == ["question_unanswered"] and cancels(client) == 1, "once"
    sess.close()


def pinger(client, clock, *heard):
    """`heard`: what the pings get, in turn; the last one for all further."""
    asked: list = []

    def ask():
        asked.append(clock.now)
        event = threading.Event()
        if heard[min(len(asked), len(heard)) - 1]:
            event.set()
        return event

    client.answers = ask
    return asked


def test_one_missed_ping_ends_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(acp_chat, "STOP_ANSWER_S", 0.01)
    clock = Clock()
    client = Agent(clock, called(), 6 * HOUR, done(), said("green"))
    asked = pinger(client, clock, True, False, False, True, False, False, True)
    sess = session(tmp_path, clock, client)
    turn(sess)
    assert len(asked) >= 7 and codes(sess) == []
    sess.close()


def test_three_missed_pings_in_a_row_end_it_over_some_minutes(tmp_path, monkeypatch):
    monkeypatch.setattr(acp_chat, "STOP_ANSWER_S", 0.01)
    clock = Clock()
    client = Agent(clock, called(), 6 * HOUR)
    asked = pinger(client, clock, False)
    sess = session(tmp_path, clock, client)
    turn(sess)
    assert codes(sess) == ["agent_silent"] and len(asked) == 3
    assert [b - a for a, b in zip(asked, asked[1:])] == pytest.approx([120, 120], abs=10)
    sess.close()


def test_after_a_sleeping_machine_the_agent_is_asked_first(tmp_path):
    clock = Clock()
    client = Agent(clock)
    asked = pinger(client, clock, True)
    sess = session(tmp_path, clock, client)

    def slept():
        clock.now += 2 * HOUR

    client.script = [said("a "), 10, slept, 20, said("b")]
    turn(sess)
    assert len(asked) == 1 and codes(sess) == [] and replies(sess) == "a b"
    client.script = [60 * HOUR]
    turn(sess, "next")
    assert len(asked) == 1 and codes(sess) == ["agent_silent"], "a silent model is not kept by pings"
    sess.close()


def test_the_first_ping_after_a_sleep_may_miss_without_a_tool_running(tmp_path, monkeypatch):
    monkeypatch.setattr(acp_chat, "STOP_ANSWER_S", 0.01)
    clock = Clock()
    client = Agent(clock)
    asked = pinger(client, clock, False, True)
    sess = session(tmp_path, clock, client)

    def slept():
        clock.now += 2 * HOUR

    client.script = [slept, 600, said("awake")]
    turn(sess)
    assert len(asked) == 2 and codes(sess) == [] and replies(sess) == "awake"
    sess.close()


def test_what_a_loading_session_replays_is_no_running_tool(tmp_path):
    clock = Clock()
    client = Agent(clock, 50 * HOUR)
    asked = pinger(client, clock, True)
    sess = session(tmp_path, clock, client)
    with sess._muted_replay():
        client.fire({"sessionId": "sid-1", "update": called("old")})
    turn(sess)
    assert asked == [] and codes(sess) == ["agent_silent"]
    sess.close()


def test_a_new_process_runs_none_of_the_old_tools(tmp_path):
    clock = Clock()
    client = Agent(clock)
    asked = pinger(client, clock, True)
    sess = session(tmp_path, clock, client)
    client.fire({"sessionId": "sid-1", "update": called("its own work")})
    assert sess._restart_child()
    client.script = [50 * HOUR]
    turn(sess)
    assert asked == [] and codes(sess) == ["agent_silent"]
    sess.close()


def test_further_chats_get_the_same_limit(tmp_path):
    sess = make_session(tmp_path, FakeClient(session_result=SESSION_RESULT), quiet_limit=123.0)
    pool = acp_chat_pool.build_pool(sess, mc=object())
    assert pool._factory("aaaaaaaa-0000-4000-8000-000000000001")._quiet_limit == 123.0
    sess.close()


def test_what_the_extension_reports_is_a_sign_of_life(tmp_path):
    clock = Clock()
    client = Agent(clock)
    sess = session(tmp_path, clock, client)
    report = lambda: sess._on_report({"type": "writing", "session": "sid-1"})  # noqa: E731
    client.script = [s for _ in range(6) for s in (HOUR, report)] + [said("written")]
    turn(sess)
    assert codes(sess) == []
    sess.close()


def test_the_clock_starts_with_the_message(tmp_path):
    clock = Clock()
    client = Agent(clock)
    sess = session(tmp_path, clock, client)
    client.script = [said("one")]
    turn(sess)
    clock.now += 30 * HOUR
    client.script = [HOUR, said("two")]
    turn(sess, "later")
    assert codes(sess) == []
    sess.close()


def test_a_tool_whose_end_never_came_does_not_stop_the_next_turn_s_clock(tmp_path):
    clock = Clock()
    client = Agent(clock, called(), said("done"))
    sess = session(tmp_path, clock, client)
    turn(sess)
    client.script = [50 * HOUR]
    turn(sess, "next")
    assert codes(sess) == ["agent_silent"]
    sess.close()


class Busy(FakeClient):
    """omp works by itself and takes no prompt: `busy_for` refusals, fifty
    seconds apart, each with a line of its own work before it (or none)."""

    def __init__(self, clock, busy_for, heard):
        super().__init__(session_result=SESSION_RESULT)
        self.clock, self.busy_for, self.heard = clock, busy_for, heard

    def prompt(self, session_id, text, timeout=600.0):
        if self.noted(text):
            return acp_client.PromptResult(stopReason="end_turn")
        if self.busy_for:
            self.busy_for -= 1
            self.clock.now += 50
            if self.heard:
                self.fire({"sessionId": session_id, "update": {"sessionUpdate": "usage_update"}})
            raise acp_client.ACPError(f"session/prompt failed: {acp_chat._ALREADY_WORKING}")
        self.calls.append(("prompt", session_id, text))
        self.fire({"sessionId": session_id, "update": said("now")})
        return acp_client.PromptResult(stopReason="end_turn")


@pytest.mark.parametrize("heard", [True, False])
def test_a_message_waits_as_long_as_the_agent_s_own_work_shows_life(tmp_path, monkeypatch, heard):
    monkeypatch.setattr(acp_chat, "_RETRY_BUSY_S", 0)
    clock = Clock()
    client = Busy(clock, busy_for=300, heard=heard)
    sess = session(tmp_path, clock, client, journal=True)
    turn(sess)
    assert [c[0] for c in client.calls].count("prompt") == (1 if heard else 0)
    assert bool(codes(sess)) is not heard
    sess.close()


def test_omp_gives_up_on_a_silent_model_before_the_chat_does():
    """The model's own watchdog says what is wrong; it has to come first."""
    env = (ROOT.parents[1] / "backend" / "app" / "services" / "harness_compat.py").read_text()
    idle_ms = [int(v) for v in re.findall(r'"PI_\w*STREAM_IDLE_TIMEOUT_MS": "(\d+)"', env)]
    assert idle_ms and acp_chat.QUIET_LIMIT_S >= max(idle_ms) / 1000 + 600


def test_the_client_waits_as_long_as_it_is_told_to(tmp_path):
    client = acp_client.ACPClient(command=["never-spawned"])
    sent: list = []
    client._send_raw = sent.append
    left = [0.001, 0.001, 0.001, 0.0]
    with pytest.raises(acp_client.ACPTimeout):
        client.prompt("sid", "go", timeout=lambda: left.pop(0))
    assert left == [] and client._pending == {}

    def answered_on_the_third_look():
        looks.append(1)
        if len(looks) == 3:
            client._dispatch({"id": sent[-1]["id"], "result": {"stopReason": "end_turn"}})
        return 0.001

    looks: list = []
    assert client.prompt("sid", "go", timeout=answered_on_the_third_look).stopReason == "end_turn"

    def answered_while_giving_up():
        looks.append(1)
        if len(looks) == 2:
            client._dispatch({"id": sent[-1]["id"], "result": {"stopReason": "end_turn"}})
            return 0.0
        return 0.001

    looks.clear()
    assert client.prompt("sid", "go", timeout=answered_while_giving_up).stopReason == "end_turn"


def test_a_frozen_agent_is_ended_by_the_clock_alone(tmp_path, monkeypatch):
    """Nobody presses Stop: one card that says why, the process is replaced."""
    monkeypatch.setattr(acp_chat.ChatSession, "QUIET_LOOK_S", 0.05)
    monkeypatch.setattr(acp_chat, "STOP_ANSWER_S", 0.5)
    chat = Chat(tmp_path)
    try:
        clock = Clock()
        chat.sess._now = clock
        chat.delegate()
        pid = _freeze(chat)
        for _ in range(400):  # looks 50 s apart on the chat's clock
            clock.now += 50
            if chat.sess.wait_idle(0.1):
                break
        assert chat.sess.wait_idle(0)
        assert not _lives(pid)
        assert [c["data"]["code"] for c in cards(chat.sess.transcript_path)] == ["agent_silent"]
        assert _notices(chat) == [], "nobody pressed Stop"
        assert len(chat.children) == 2
        chat.sess.prompt("next")
        assert chat.sess.wait_idle(5) and chat.end_of_turn() == "stop"
    finally:
        chat.sess.close()


def test_a_slow_tool_in_a_living_agent_is_left_alone(tmp_path, monkeypatch):
    """The real client, the helper's call open, hours on the clock."""
    monkeypatch.setattr(acp_chat.ChatSession, "QUIET_LOOK_S", 0.05)
    chat = Chat(tmp_path)
    try:
        clock = Clock()
        chat.sess._now = clock
        chat.delegate()
        asked = threading.Event()
        real = chat.children[0].answers
        monkeypatch.setattr(chat.children[0], "answers", lambda: (real(), asked.set())[0])
        clock.now += 10 * HOUR
        assert asked.wait(5)
        assert not chat.sess.wait_idle(0.5)
        assert cards(chat.sess.transcript_path) == []
        assert chat.stop() < 5, "and a person still can"
    finally:
        chat.sess.close()


def test_an_agent_that_dies_while_told_to_stop_is_reported_as_silent(tmp_path, monkeypatch):
    """The card says why the reply ended, not that a process died."""
    monkeypatch.setattr(acp_chat.ChatSession, "QUIET_LOOK_S", 0.05)
    monkeypatch.setattr(acp_chat, "STOP_ANSWER_S", 0.5)
    monkeypatch.setattr(acp_chat, "PING_AGAIN_S", 0.0)
    chat = Chat(tmp_path)
    try:
        clock = Clock()
        chat.sess._now = clock
        chat.delegate()
        child = chat.children[0]
        pid, told = child._proc.pid, chat.sess._time_is_up

        def dies():
            told()
            os.kill(pid, signal.SIGKILL)
            child._proc.wait(5)

        monkeypatch.setattr(chat.sess, "_time_is_up", dies)
        monkeypatch.setattr(child, "answers", lambda: threading.Event())
        clock.now += acp_chat.QUIET_LIMIT_S + 1
        assert chat.sess.wait_idle(15)
        assert [c["data"]["code"] for c in cards(chat.sess.transcript_path)] == ["agent_silent"]
        chat.sess.prompt("next")
        assert chat.sess.wait_idle(5) and chat.end_of_turn() == "stop"
        assert len(chat.children) == 2
    finally:
        chat.sess.close()
