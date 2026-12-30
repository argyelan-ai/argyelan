#!/usr/bin/env python3
"""What fills the context is asked of the agent while nothing runs, and nobody
notices the question.

`Counting` answers `/context` as omp 18.14.2 did over ACP (measured): at once,
in one piece with colours, `end_turn` without `usage`, nothing in its record;
its four parts add up to the `used` of the last `usage_update`. Sent while a
prompt runs it ends that prompt (measured). Not measured, only the same rule
read the other way round: a prompt that is sent while `/context` runs ends
`/context`; and that omp refuses it while it works by itself, as it refuses
any other prompt."""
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
import acp_client  # noqa: E402
from test_acp_chat import SESSION_RESULT, make_session, read_lines  # noqa: E402
from test_acp_chat_interrupted import prompts, wait_for  # noqa: E402
from test_acp_chat_journal import kill, lines  # noqa: E402
from test_acp_chat_steer import A, B, C, Steered, row, said, send, start, steered_with  # noqa: E402

SIZE, RESERVE = 1_048_576, 157_286
FIXED = (("System prompt", 2612), ("System tools", 4092), ("System context", 120))
BASE = sum(n for _, n in FIXED)


def report_of(messages: int, size: int = SIZE) -> str:
    rows = [*FIXED, ("Messages", messages), ("Auto-compact buf", RESERVE),
            ("Free", size - BASE - messages - RESERVE)]
    return "\n".join([f"Context window: {size} tokens (1% used)", *(
        f"  {name:<16} [\x1b[38;5;243m░░\x1b[39m\x1b[1m\x1b[38;5;39m░\x1b[22m\x1b[39m] 0%  {n} tokens" for name, n in rows)])


class Counting(Steered):
    """`asked`: behind how many prompts each `/context` came. `gate`: holds the
    answer back until it is set, `silent`: none comes. `on_ask` runs before the
    answer. `messages`: what the conversation fills; each answer adds 100."""

    def __init__(self, *, offers=True, **kw):
        super().__init__(**kw)
        self._session_result = self.last_session_result = {
            **self._session_result, "availableCommands": [
                *self._session_result["availableCommands"], *([{"name": "context"}] if offers else [])]}
        self.asked: list[int] = []
        self.broke: list[str] = []
        self.asking, self.gate, self.silent = threading.Event(), None, False
        self.on_ask = lambda: None
        self.messages, self.off = 1000, 0
        self._out: str | None = None

    def says_used(self, used: int, size: int = SIZE) -> None:
        self.fire({"sessionId": "sid-1", "update": {"sessionUpdate": "usage_update", "size": size, "used": used}})

    def answers(self, text: str, message_id: str = "ctx") -> None:
        self.fire({"sessionId": "sid-1", "update": {"sessionUpdate": "agent_message_chunk", "messageId": message_id,
                                                    "content": {"type": "text", "text": text}}})

    def prompt(self, session_id, text, timeout=600.0):
        if self._out is not None:
            self.broke.append(self._out)
        self._out = text
        try:
            if text == "/context":
                self.asked.append(len(prompts(self)))
                self.asking.set()
                self.on_ask()
                if self.silent:
                    raise acp_client.ACPTimeout("no response for session/prompt")
                if self.gate is not None:
                    assert self.gate.wait(5)
                self.answers(report_of(self.messages + self.off))
                return acp_client.PromptResult(stopReason="end_turn")
            result = super().prompt(session_id, text, timeout)
            if text.startswith("/"):
                return result
            self.messages += 100
            self.says_used(BASE + self.messages)
            return result
        finally:
            self._out = None


def context(sess) -> dict:
    return sess.state()["context"] or {}


def parts(sess) -> dict:
    return {p["id"]: p["tokens"] for p in context(sess).get("breakdown", {}).get("parts", [])}


def quiet(sess) -> bool:
    """Nothing runs, and nothing is asked."""
    return sess.wait_idle(5) and wait_for(lambda: not sess._counting)


def ask_first(sess, text="hi", message_id=A) -> None:
    send(sess, text, message_id)
    assert wait_for(lambda: parts(sess))
    assert quiet(sess)


def in_question(tmp_path, client=None, **kw):
    """One message is answered, and the question behind it is out."""
    client = client or Counting(**kw)
    client.gate = threading.Event()
    sess = start(tmp_path, client)
    send(sess, "first", A)
    assert client.asking.wait(5) and sess.wait_idle(5)
    return sess, client


def shown(sess) -> str:
    return json.dumps(read_lines(sess.transcript_path), ensure_ascii=False)


# ── what is said ──────────────────────────────────────────────────────────


def test_after_an_answer_the_parts_add_up_to_the_total(tmp_path):
    client = Counting()
    sess = start(tmp_path, client)
    ask_first(sess)
    now = context(sess)
    assert parts(sess) == {"system": 2612, "tools": 4092, "memory": 120, "messages": 1100}
    assert sum(parts(sess).values()) == now["used"] == BASE + 1100 and now["size"] == SIZE
    assert now["breakdown"]["reserve"] == RESERVE and now["breakdown"]["at"].startswith("20")
    assert now["breakdown"]["parts"][0] == {"id": "system", "label": "System prompt", "tokens": 2612}
    assert set(now["breakdown"]) == {"at", "parts", "reserve"}
    mirror = json.loads((tmp_path / "sessions" / "acp-chat-state.json").read_text())
    assert mirror["context"] == now
    sess.close()


def test_the_record_says_them_and_the_next_end_has_them_with_their_own_time(tmp_path):
    client = Counting()
    sess = start(tmp_path, client)
    ask_first(sess)
    first = context(sess)["breakdown"]
    told, = [x["context"] for x in lines(tmp_path, "state") if "context" in x]
    assert told == {"used": BASE + 1100, "size": SIZE, "breakdown": first}
    client.silent = True
    send(sess, "again", B)
    assert wait_for(lambda: len(client.asked) == 2) and quiet(sess)
    ends = [x["context"] for x in lines(tmp_path, "turn_ended")]
    assert ends == [{"used": BASE + 1100, "size": SIZE}, {"used": BASE + 1200, "size": SIZE, "breakdown": first}]
    assert context(sess)["used"] == BASE + 1200 and context(sess)["breakdown"] == first
    sess.close()


def test_the_same_count_again_writes_nothing(tmp_path, monkeypatch):
    client = Counting()
    sess = start(tmp_path, client)
    ask_first(sess)
    before = context(sess), len(lines(tmp_path))
    monkeypatch.setattr(acp_chat, "_now_iso", lambda: "2099-01-01T00:00:00Z")
    sess._count_context()
    assert len(client.asked) == 2 and (context(sess), len(lines(tmp_path))) == before
    sess.close()


@pytest.mark.parametrize("wrong", ["sum", "size", "words"])
def test_without_a_count_of_the_same_moment_there_is_only_the_total(tmp_path, wrong):
    client = Counting()
    if wrong == "sum":
        client.off = 1
    elif wrong == "size":
        client.on_ask = lambda: client.says_used(BASE + client.messages, SIZE * 2)
    else:
        client.answers = lambda text, message_id="ctx", tell=client.answers: tell("Context: about 1%", message_id)
    sess = start(tmp_path, client)
    send(sess, "hi", A)
    assert client.asking.wait(5) and quiet(sess)
    assert context(sess)["used"] == BASE + 1100 and "breakdown" not in context(sess)
    assert "about 1%" not in shown(sess) + json.dumps(lines(tmp_path))
    sess.close()


def test_a_shorter_conversation_does_not_keep_the_old_parts(tmp_path):
    client = Counting()
    sess = start(tmp_path, client)
    ask_first(sess)
    client.says_used(BASE + 5000)
    assert parts(sess)["messages"] == 1100, "a new total alone leaves them"
    client.reports({"type": "compaction", "session": "sub", "id": "k0"})
    assert parts(sess), "that was a helper's"
    client.reports({"type": "compaction", "session": "sid-1", "id": "k1", "at": int(time.time() * 1000)})
    assert "breakdown" not in context(sess) and context(sess)["used"] == BASE + 5000
    assert "breakdown" not in sess._journal.map._usage_window
    sess.close()


def test_a_total_below_the_parts_ends_them_without_the_extension_too(tmp_path):
    client = Counting()
    sess = start(tmp_path, client)
    ask_first(sess)
    client.says_used(BASE + 10)
    assert "breakdown" not in context(sess) and "breakdown" not in sess._journal.map._usage_window
    sess.close()


def test_a_new_conversation_begins_without_them(tmp_path):
    client = Counting()
    client._new_ids = ["sid-1", "sid-2"]
    sess = start(tmp_path, client)
    ask_first(sess)
    assert sess.new_session()["ok"] and quiet(sess)
    assert sess.state()["context"] is None and len(client.asked) == 1, "nothing is known, nothing is asked"
    sess.close()


def test_a_session_that_cannot_be_opened_again_leaves_nothing_of_its_context(tmp_path):
    client = Counting()
    client._new_ids = ["sid-1", "sid-2"]
    sess = start(tmp_path, client)
    ask_first(sess)

    def refuses(*_a, **_k):
        raise acp_client.ACPError("no such session")

    client.resume_session = client.load_session = refuses
    sess._restart_child()
    assert sess.state()["sessionId"] == "sid-2" and sess.state()["context"] is None
    sess.close()


# ── nobody notices ────────────────────────────────────────────────────────


def test_the_question_is_nowhere_in_the_chat(tmp_path):
    client = Counting()
    sess = start(tmp_path, client)
    ask_first(sess)
    state = sess.state()
    assert not state["busy"] and state["turn"] == 1 and state["current"] is None and state["queue"] == []
    everything = shown(sess) + json.dumps(lines(tmp_path), ensure_ascii=False)
    assert "Context window" not in everything and "/context" not in everything
    assert len(lines(tmp_path, "turn_started")) == len(lines(tmp_path, "turn_ended")) == 1
    end, = lines(tmp_path, "turn_ended")
    assert end["cost"] is None and client.broke == []
    rows = json.loads((tmp_path / "state" / "acp-chat-deliveries.json").read_text())["messages"] \
        if (tmp_path / "state" / "acp-chat-deliveries.json").exists() else [{"id": A}]
    assert [r["id"] for r in rows] == [A]
    sess.close()


def test_while_it_is_asked_the_chat_rests(tmp_path):
    sess, client = in_question(tmp_path)
    assert sess.state()["busy"] is False and sess.wait_idle(0) and not sess.works_for_a_person()
    client.gate.set()
    assert wait_for(lambda: parts(sess))
    sess.close()


def test_once_for_each_rest_and_not_between_two_that_wait(tmp_path):
    gate = threading.Event()
    client = Counting(can=False, turns=[{"chunks": ["a"], "gate": gate}])
    sess = start(tmp_path, client)
    send(sess, "one", A)
    assert wait_for(lambda: prompts(client) == ["one"])
    send(sess, "two", B)
    assert client.asked == []
    gate.set()
    assert wait_for(lambda: parts(sess)) and quiet(sess)
    time.sleep(0.1)
    assert client.asked == [2] and client.broke == []
    sess.close()


def test_what_a_stop_holds_is_a_message_that_waits(tmp_path):
    client = Counting(can=False, turns=[{"chunks": ["a"], "block": True, "stopReason": "cancelled"}])
    sess = start(tmp_path, client)
    send(sess, "one", A)
    assert wait_for(lambda: "".join(sess._full_text) == "a")
    send(sess, "two", B)
    sess.cancel()
    assert sess.wait_idle(5)
    time.sleep(0.1)
    assert [j["text"] for j in sess.state()["queue"]] == ["two"] and client.asked == []
    sess.close()


@pytest.mark.parametrize("why", ["not offered", "another agent", "no journal"])
def test_who_cannot_be_asked_is_not_asked(tmp_path, why):
    client = Counting(offers=why != "not offered")
    client.folder = tmp_path / "sessions"
    sess = make_session(tmp_path, client, journal=why != "no journal",
                        driver="hermes" if why == "another agent" else "omp")
    sess.start()
    send(sess, "hi", A)
    assert sess.wait_idle(5)
    time.sleep(0.1)
    assert client.asked == [] and context(sess)["used"] == BASE + 1100
    sess.close()


@pytest.mark.parametrize("at_work", ["itself", "a helper"])
def test_an_agent_that_works_by_itself_is_not_asked(tmp_path, at_work):
    client = Counting()
    sess = start(tmp_path, client)
    known = sess._journal.map
    if at_work == "itself":
        known.open_turns = lambda: {"t-own": "own"}
    else:
        known.open_helpers = lambda: ["h1"]
    send(sess, "hi", A)
    assert sess.wait_idle(5)
    time.sleep(0.1)
    assert client.asked == []
    sess.close()


def test_a_process_that_is_gone_is_not_started_for_it(tmp_path):
    client = Counting()
    sess = start(tmp_path, client)
    sess._client_alive = lambda: False
    sess._apply_context_fill({"size": SIZE, "used": BASE + 1000})
    client.calls.clear()
    sess._count_context()
    assert client.asked == [] and client.calls == []
    sess.close()


# ── a person comes first ──────────────────────────────────────────────────


@pytest.mark.parametrize("mode", ["queue", "now"])
def test_a_message_during_the_question_is_a_turn_of_its_own_and_once(tmp_path, mode):
    sess, client = in_question(tmp_path)
    answer = send(sess, "second", B, mode=mode)
    assert answer["ok"] and answer.get("turn") == 2
    time.sleep(0.1)
    assert prompts(client) == ["first"] and client.broke == [], "it does not end the question"
    client.gate.set()
    assert wait_for(lambda: prompts(client) == ["first", "second"]) and quiet(sess)
    assert row(sess, B)["reason"] == "answered" and steered_with(client) == []
    assert len(lines(tmp_path, "turn_ended")) == 2 and len(said(tmp_path, B)) == 1
    assert client.broke == [] and wait_for(lambda: client.asked == [1, 2])
    sess.close()


def test_a_second_one_steers_the_turn_of_the_first_never_the_question(tmp_path):
    sess, client = in_question(tmp_path)
    turn = threading.Event()
    client.turns.append({"chunks": ["ok "], "gate": turn})
    client.outcomes = [True]
    send(sess, "second", B)
    send(sess, "third", C)
    time.sleep(0.1)
    assert steered_with(client) == [], "the question is no turn"
    client.gate.set()
    assert wait_for(lambda: steered_with(client) == ["third"])
    client.says("and that")
    turn.set()
    assert quiet(sess)
    assert prompts(client) == ["first", "second"] and client.model.count("third") == 1
    assert row(sess, C)["reason"] == "answered" and "/context" not in client.model
    sess.close()


def test_a_stop_during_the_question_ends_the_message_behind_it(tmp_path):
    sess, client = in_question(tmp_path)
    send(sess, "second", B)
    sess.cancel()
    client.gate.set()
    assert quiet(sess)
    assert prompts(client) == ["first"] and not sess.state()["busy"]
    client.gate = None
    send(sess, "third", C)
    assert wait_for(lambda: prompts(client) == ["first", "third"]) and quiet(sess)
    assert row(sess, C)["reason"] == "answered"
    sess.close()


def test_taken_back_during_the_question_it_never_goes_out(tmp_path):
    sess, client = in_question(tmp_path, can=False)
    send(sess, "second", B)
    send(sess, "third", C)
    assert sess.message_op("withdraw", C)["ok"]
    client.gate.set()
    assert quiet(sess) and prompts(client) == ["first", "second"]
    assert row(sess, C)["reason"] == "withdrawn"
    sess.close()


def test_what_the_agent_says_beside_the_question_is_not_lost(tmp_path):
    client = Counting()

    def a_job_ends():
        if len(client.asked) == 1:
            client.answers("The job ", "own")
            client.answers("is done.", "own")
    client.on_ask = a_job_ends
    sess, client = in_question(tmp_path, client)
    client.gate.set()
    assert wait_for(lambda: parts(sess)) and quiet(sess)
    sess._journal.do("flush_loose")
    notice, = [x["data"] for x in lines(tmp_path, "entry") if x["kind"] == "notice"]
    assert notice["text"] == "The job is done."
    sess.close()


# ── no answer ─────────────────────────────────────────────────────────────


def test_no_answer_costs_nothing_but_the_parts(tmp_path):
    client = Counting()
    client.silent = True
    sess = start(tmp_path, client)
    before = len([c for c in client.calls if c[0] in ("_ensure_process", "resume_session")])
    send(sess, "hi", A)
    assert client.asking.wait(5) and quiet(sess)
    assert context(sess)["used"] == BASE + 1100 and "breakdown" not in context(sess)
    client.answers(report_of(client.messages))  # it comes after all
    client.silent = False
    send(sess, "again", B)
    assert wait_for(lambda: parts(sess)) and quiet(sess)
    assert len([c for c in client.calls if c[0] in ("_ensure_process", "resume_session")]) == before
    sess._journal.do("flush_loose")
    assert "Context window" not in shown(sess) + json.dumps(lines(tmp_path))
    assert sess.state()["lastError"] is None and not [x for x in lines(tmp_path, "entry") if x["kind"] in ("error", "notice")]
    sess.close()


def test_whoever_asks_for_it_himself_gets_the_answer(tmp_path):
    client = Counting()
    client.silent = True
    sess = start(tmp_path, client)
    send(sess, "hi", A)
    assert client.asking.wait(5) and quiet(sess)
    client.silent = False
    send(sess, "/context", B)
    assert quiet(sess)
    assert "Context window" in json.dumps(lines(tmp_path, "entry"))
    sess.close()


def test_the_limit_is_short_and_a_message_waits_no_longer(tmp_path, monkeypatch):
    seen = []
    client = Counting()
    ask = client.prompt
    client.prompt = lambda sid, text, timeout=600.0: (seen.append(timeout) if text == "/context" else None, ask(sid, text, timeout))[1]
    monkeypatch.setattr(acp_chat, "COUNT_ANSWER_S", 0.2)
    sess, client = in_question(tmp_path, client)
    assert seen == [0.2]
    monkeypatch.setattr(sess, "COUNT_OVER_S", 0.1)
    client.turns.append({"chunks": ["the second answer"]})
    send(sess, "second", B)  # the question hangs, whatever its limit says
    assert wait_for(lambda: prompts(client) == ["first", "second"]) and sess.wait_idle(5)
    client.gate.set()
    assert "the second answer" in json.dumps(lines(tmp_path, "entry"))
    sess.close()
    assert "Context window" not in shown(sess) + json.dumps(lines(tmp_path))


# ── a restart ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("replays", [False, True])
def test_they_outlive_the_daemon(tmp_path, replays):
    client = Counting()
    sess = start(tmp_path, client)
    ask_first(sess)
    first = context(sess)
    kill(sess)
    after = Counting(offers=False)
    after.can_resume = not replays
    if replays:
        load = after.load_session
        after.load_session = lambda *a, **k: (after.says_used(BASE + 1100), load(*a, **k))[1]
    again = start(tmp_path, after)
    assert context(again) == first
    send(again, "go on", B)
    assert again.wait_idle(5)
    assert lines(tmp_path, "turn_ended")[-1]["context"] == {
        "used": BASE + 1100, "size": SIZE, "breakdown": first["breakdown"]}
    again.close()


def test_opened_again_it_is_asked_once_when_the_agent_offers_it(tmp_path):
    """omp names its commands a moment after the session is open."""
    client = Counting()
    client.off = 1  # no parts yet
    sess = start(tmp_path, client)
    send(sess, "hi", A)
    assert client.asking.wait(5) and quiet(sess)
    kill(sess)
    after = Counting(offers=False)
    after.messages = 1100
    again = start(tmp_path, after)
    time.sleep(0.1)
    assert after.asked == []
    after.fire({"sessionId": "sid-1", "update": {"sessionUpdate": "available_commands_update",
                                                 "availableCommands": [{"name": "context"}]}})
    assert wait_for(lambda: parts(again)) and quiet(again)
    time.sleep(0.1)
    assert after.asked == [0]
    again.close()


@pytest.mark.parametrize("stored", ["x", [], {"parts": 1}, {"parts": [{"tokens": "9"}]}, {"at": None, "parts": []}])
def test_a_mirror_with_nonsense_does_not_stop_the_start(tmp_path, stored):
    client = Counting()
    sess = start(tmp_path, client)
    ask_first(sess)
    kill(sess)
    mirror = tmp_path / "sessions" / "acp-chat-state.json"
    kept = json.loads(mirror.read_text())
    kept["context"]["breakdown"] = stored
    mirror.write_text(json.dumps(kept))
    again = start(tmp_path, Counting(offers=False))
    assert context(again)["used"] == BASE + 1100 and "breakdown" not in context(again)
    again.close()


@pytest.mark.parametrize("session, keeps", [("sid-old", True), ("sid-other", False)])
def test_a_switch_takes_the_parts_only_within_the_same_session(tmp_path, session, keeps):
    from test_acp_chat_switch import A as CHAT, EV1, FakeMc, Pool, _client, _open

    mc = FakeMc()
    p = Pool(tmp_path, mc, [_client(), _client(sid=session)])
    try:
        chat = _open(p)
        assert chat.wait_idle(5)
        split = {"at": None, "parts": [{"id": "other", "label": "x", "tokens": 5}], "reserve": 1}
        chat._context = {"used": 5, "size": 10, "pct": 50.0, "breakdown": split}
        p.send({"op": "switch", "chatId": CHAT, "switchEventId": EV1, "action": "resume",
                "nativeSessionId": session, "tryNativeLoad": True})
        assert wait_for(lambda: mc.reports) and chat.wait_idle(5)
        assert mc.reports[0][2]["nativeSessionId"] == session and mc.reports[0][2]["nativeResume"] is True
        assert ("breakdown" in chat.state()["context"]) is keeps
    finally:
        p.close()
