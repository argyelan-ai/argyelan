#!/usr/bin/env python3
"""A message that steers is held by the chat's extension while the model
thinks or writes, and can be taken back until the agent's next step
(ADR-117 §9, `hold`). Whoever still has it decides: "taken back" means the
agent never saw it.

`Holding` stands in for the extension of the image (`mc-chat-ext.mjs`), as it
was measured with the real omp 18.14.2: it keeps a message while no command
runs, gives it to omp when a command begins or a step that called one ends,
and gives it back to the daemon when a step ends without one. Its answers come
on a thread of their own, as they come on their own pipe."""
from __future__ import annotations

import json
import queue
import time
import sys
import threading
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import acp_chat  # noqa: E402
import acp_chat_delivery as delivery  # noqa: E402
import chat_journal  # noqa: E402
from test_acp_chat_interrupted import prompts, wait_for  # noqa: E402
from test_acp_chat_journal import kill, lines  # noqa: E402
from test_acp_chat_steer import A, B, C, Steered, at_work, row, said, send, settled, start, steered_with  # noqa: E402

FILE_LINE = "[File: chat/files/plan.pdf | name \"plan.pdf\" | PDF | 12 KB | read it with the read tool]"


class Holding(Steered):
    """`answers`: False, the extension is there but says nothing. `holds`:
    False, an image without it."""

    def __init__(self, *, answers=True, holds=True, **kw):
        super().__init__(**kw)
        self.holds = holds
        self.answers = answers
        self.answers_withdraw = True
        self.kept: list[tuple[str, str]] = []
        self.ops: list[dict] = []
        self.command_runs = False
        self.stopped = False
        self.running = False
        self.dies = False  # omp's process ends with this turn
        self.late = 0.0  # its answers come so much later
        self.stall = 0.0  # once, before the next answer: they all come together after it
        self.before_withdraw = None  # what omp does before the extension reads a withdraw
        self._out: "queue.Queue" = queue.Queue()
        threading.Thread(target=self._tell, daemon=True).start()

    def _tell(self):
        while True:
            line = self._out.get()
            time.sleep(self.late)
            if self.stall:
                time.sleep(self.stall)
                self.stall = 0.0
            if self.reports is not None:
                self.reports(line)

    def _say(self, message_id, state, session="sid-1"):
        self._out.put({"type": "hold", "session": session, "id": message_id, "state": state})

    def control(self, op, timeout=2.0):
        self.ops.append(op)
        if not self.answers:
            return True
        if op["op"] == "hold":
            if not self.running or self.stopped or self.command_runs:
                self._say(op["id"], "refused", op["session"])
            else:
                self.kept.append((op["id"], op["text"]))
                self._say(op["id"], "held", op["session"])
        elif op["op"] == "withdraw" and not self.answers_withdraw:
            pass
        elif op["op"] == "withdraw":
            if self.before_withdraw is not None:
                self.before_withdraw()
            mine = next((k for k in self.kept if k[0] == op["id"]), None)
            if mine is not None:
                self.kept.remove(mine)
            self._say(op["id"], "withdrawn" if mine else "unheld", op["session"])
        elif op["op"] == "stop":
            self.stopped = True
            self.give_back()
            self._say(None, "stopped", op["session"])
        return True

    # -- what omp does --------------------------------------------------------

    def release(self):
        """A command begins, or a step that called one ends: omp has them now."""
        kept, self.kept = self.kept, []
        for message_id, text in kept:
            self.held.append((chat_journal.now_ms(), text))
            self.calls.append(("released", message_id, text))
            self._say(message_id, "released")

    def give_back(self):
        kept, self.kept = self.kept, []
        for message_id, _ in kept:
            self._say(message_id, "back")

    def step_ends(self, tool=True):
        self.release() if tool and not self.stopped else self.give_back()

    def prompt(self, session_id, text, timeout=600.0):
        self.running, self.stopped = True, False
        try:
            return super().prompt(session_id, text, timeout)
        finally:
            if self.dies:
                self.kept = []  # the extension is gone with omp
            else:
                self.give_back()  # `agent_end`
            self.running = False


def holding(tmp_path, **kw):
    return at_work(tmp_path, Holding(**kw))


def held(sess, message_id) -> bool:
    return wait_for(lambda: row(sess, message_id)["state"] == "held")


def released_with(client) -> list[str]:
    return [c[2] for c in client.calls if c[0] == "released"]


def journal_states(tmp_path, message_id) -> list[str]:
    return [("held" if x.get("held") else x["status"]) for x in lines(tmp_path, "message") if x["id"] == message_id]


# ── held, and taken back ──────────────────────────────────────────────────


def test_while_the_model_thinks_it_is_held_and_taken_back_the_agent_never_sees_it(tmp_path):
    sess, client, gate = holding(tmp_path)
    assert send(sess, "Blue instead.", B)["ok"]
    assert held(sess, B)
    assert journal_states(tmp_path, B) == ["accepted", "held"]
    assert {k: v for k, v in client.ops[0].items() if k != "by"} == {"op": "hold", "session": "sid-1", "id": B, "text": "Blue instead."}
    back = sess.message_op("withdraw", B)
    assert back["ok"] and back["text"] == "Blue instead.", back
    assert back["delivery"]["state"] == "ended" and back["delivery"]["reason"] == "withdrawn"
    client.step_ends()
    client.says("two")
    settled(sess, client, gate)
    assert "Blue instead." not in client.model and steered_with(client) == [] and released_with(client) == []
    assert prompts(client) == ["Five files, red."]
    assert journal_states(tmp_path, B) == ["accepted", "held", "withdrawn"]
    assert not said(tmp_path, B), "no entry: it was never in the conversation"


def test_taken_back_twice_from_two_devices_both_hear_the_same(tmp_path):
    sess, client, gate = holding(tmp_path)
    send(sess, "Blue.", B)
    assert held(sess, B)
    answers: list[dict] = []
    both = [threading.Thread(target=lambda: answers.append(sess.message_op("withdraw", B))) for _ in range(2)]
    began = time.monotonic()
    client.late = 0.2  # the first is still being taken when the second asks
    for t in both:
        t.start()
    for t in both:
        t.join(5)
    assert time.monotonic() - began < 1.5, "the second hears it when the first does, not after its whole wait"
    assert [(a["ok"], a.get("text")) for a in answers] == [(True, "Blue."), (True, "Blue.")], answers
    assert sess.message_op("withdraw", B)["text"] == "Blue."
    assert [o["op"] for o in client.ops].count("withdraw") == 1
    settled(sess, client, gate)


def test_a_file_comes_back_with_it_and_goes_with_it(tmp_path):
    sess, client, gate = holding(tmp_path)
    send(sess, f"Use this.\n{FILE_LINE}", B)
    assert held(sess, B)
    assert sess.message_op("withdraw", B)["text"] == f"Use this.\n{FILE_LINE}"
    send(sess, f"Use that.\n{FILE_LINE}", C)
    assert held(sess, C)
    client.release()
    assert wait_for(lambda: said(tmp_path, C))
    client.says("two")
    settled(sess, client, gate)
    assert released_with(client) == [f"Use that.\n{FILE_LINE}"] and client.model[-1] == f"Use that.\n{FILE_LINE}"


# ── it goes in ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("moment", ["a command begins", "the step that called one ends"])
def test_it_goes_in_at_the_agents_next_step_and_then_it_is_too_late(tmp_path, moment):
    sess, client, gate = holding(tmp_path)
    send(sess, "Blue.", B)
    assert held(sess, B)
    client.release() if moment == "a command begins" else client.step_ends(tool=True)
    assert wait_for(lambda: said(tmp_path, B))
    assert row(sess, B)["state"] == "handed_over"
    late = sess.message_op("withdraw", B)
    assert late["ok"] is False and late["error"] == "already_running"
    client.says("two")
    gate.set()
    assert sess.wait_idle(5)
    assert row(sess, B) == {"state": "ended", "attempt": 1, "reason": "answered"}
    sess.close()
    assert client.model == ["Five files, red.", "Blue."] and prompts(client) == ["Five files, red."], "once, in the turn"
    assert steered_with(client) == [] and released_with(client) == ["Blue."]
    assert said(tmp_path, B)[0]["steered"] is True


def test_while_a_command_runs_it_goes_at_once_as_it_did_before(tmp_path):
    sess, client, gate = holding(tmp_path)
    client.command_runs = True
    assert send(sess, "Blue.", B)["delivery"]["state"] == "steering"
    assert wait_for(lambda: said(tmp_path, B))
    assert steered_with(client) == ["Blue."] and released_with(client) == []
    assert "held" not in journal_states(tmp_path, B)
    client.says("two")
    settled(sess, client, gate)


def test_a_step_without_a_command_gives_it_back_and_it_runs_once_as_the_next_message(tmp_path):
    sess, client, gate = holding(tmp_path)
    client.turns.append({"chunks": ["blue it is"]})
    send(sess, "Blue.", B)
    assert held(sess, B)
    client.step_ends(tool=False)
    assert wait_for(lambda: row(sess, B)["state"] != "held")
    import time
    time.sleep(0.5)  # the turn still runs: it is not given to the extension once more
    assert [o["op"] for o in client.ops] == ["hold"]
    gate.set()
    assert wait_for(lambda: len(prompts(client)) == 2) and sess.wait_idle(5)
    assert prompts(client) == ["Five files, red.", "Blue."] and steered_with(client) == [] and released_with(client) == []
    assert row(sess, B) == {"state": "ended", "attempt": 1, "reason": "answered"}
    assert not any(c[0] == "resume_session" for c in client.calls), "given back by the extension: the session is not dropped"
    sess.close()
    assert "steered" not in said(tmp_path, B)[-1], "a message like any other"


def test_what_is_held_goes_before_what_waits_for_the_end(tmp_path):
    sess, client, gate = holding(tmp_path)
    client.turns += [{"chunks": ["b"]}, {"chunks": ["c"]}]
    client.late = 0.3  # the end of the turn is here first
    send(sess, "Blue.", B)
    assert held(sess, B)
    assert sess.prompt("Then sum up.", mode="queue", origin="operator", message_id=C)["ok"]
    gate.set()
    assert wait_for(lambda: len(prompts(client)) == 3) and sess.wait_idle(5)
    assert prompts(client) == ["Five files, red.", "Blue.", "Then sum up."]
    assert not any(c[0] == "resume_session" for c in client.calls), "given back by the extension: the session is not dropped"
    sess.close()


def test_two_held_the_first_taken_back_the_second_goes_in(tmp_path):
    sess, client, gate = holding(tmp_path)
    send(sess, "Blue.", B)
    assert held(sess, B)
    send(sess, "And f5 green.", C)
    assert held(sess, C)
    assert sess.message_op("withdraw", B)["text"] == "Blue."
    assert row(sess, C)["state"] == "held"
    client.release()
    assert wait_for(lambda: said(tmp_path, C))
    client.says("two")
    settled(sess, client, gate)
    assert released_with(client) == ["And f5 green."] and "Blue." not in client.model


def test_taken_back_in_the_moment_it_went_in_says_so_and_it_counts_once(tmp_path):
    """The extension has one thread: what it did first is the truth."""
    sess, client, gate = holding(tmp_path)
    send(sess, "Blue.", B)
    assert held(sess, B)
    real = client.control

    def released_first(op, timeout=2.0):
        if op["op"] == "withdraw":
            client.release()
        return real(op, timeout)

    client.control = released_first
    late = sess.message_op("withdraw", B)
    assert late["ok"] is False and late["error"] == "already_running", late
    client.says("two")
    settled(sess, client, gate)
    assert client.model.count("Blue.") == 1 and prompts(client) == ["Five files, red."]


# ── a Stop ────────────────────────────────────────────────────────────────


def test_a_take_back_the_extension_does_not_answer_takes_nothing_back(tmp_path, monkeypatch):
    monkeypatch.setattr(acp_chat.ChatSession, "HOLD_ANSWER_S", 0.2)
    sess, client, gate = holding(tmp_path)
    assert send(sess, "Blue.", B)["ok"]
    assert held(sess, B)
    client.answers_withdraw = False
    unknown = sess.message_op("withdraw", B)
    assert (unknown["ok"], unknown["error"]) == (False, "hold_unknown")
    assert row(sess, B)["state"] == "held", "still held: nobody said that the agent will not get it"
    client.step_ends(tool=True)
    assert wait_for(lambda: row(sess, B)["state"] == "handed_over")
    gate.set()
    assert sess.wait_idle(5)
    sess.close()
    assert released_with(client) == ["Blue."] and "Blue." not in prompts(client), "once"


def test_a_stop_takes_a_held_one_back_like_one_that_waits(tmp_path):
    client = Holding(turns=[{"chunks": ["one "], "block": True, "stopReason": "cancelled"}])
    sess = start(tmp_path, client)
    send(sess, "Five files, red.", A)
    assert wait_for(lambda: "".join(sess._full_text) == "one ")
    send(sess, "Blue.", B)
    assert held(sess, B)
    answer = sess.cancel(take_back=True)
    assert [(w["messageId"], w["text"]) for w in answer["withdrawn"]] == [(B, "Blue.")], answer
    assert {"op": "stop", "session": "sid-1"} in client.ops
    client.release()  # a command would begin: after a Stop nothing goes
    assert sess.wait_idle(5)
    sess.close()
    assert "Blue." not in client.model and released_with(client) == [] and prompts(client) == ["Five files, red."]


def test_a_stop_that_keeps_them_keeps_a_held_one_for_the_next_message(tmp_path):
    client = Holding(turns=[{"chunks": ["one "], "block": True, "stopReason": "cancelled"}, {"chunks": ["b"]}, {"chunks": ["c"]}])
    sess = start(tmp_path, client)
    send(sess, "Five files, red.", A)
    assert wait_for(lambda: "".join(sess._full_text) == "one ")
    send(sess, "Blue.", B)
    assert held(sess, B)
    sess.cancel()
    assert sess.wait_idle(5)
    assert row(sess, B)["state"] == "queued" and prompts(client) == ["Five files, red."], "held by the Stop"
    send(sess, "Green.", C)
    assert wait_for(lambda: len(prompts(client)) == 3) and sess.wait_idle(5)
    sess.close()
    assert prompts(client)[1:] == ["Blue.", "Green."] and released_with(client) == []


# ── nobody answers, an older image, a restart ─────────────────────────────


def test_an_image_without_it_steers_as_before(tmp_path):
    sess, client, gate = holding(tmp_path, holds=False)
    send(sess, "Blue.", B)
    assert wait_for(lambda: said(tmp_path, B))
    assert client.ops == [] and steered_with(client) == ["Blue."]
    client.says("two")
    settled(sess, client, gate)


def test_an_extension_that_does_not_answer_cannot_hold_it_steers_as_before(tmp_path, monkeypatch):
    monkeypatch.setattr(acp_chat.ChatSession, "HOLD_ANSWER_S", 0.1)
    sess, client, gate = holding(tmp_path, answers=False)
    send(sess, "Blue.", B)
    assert wait_for(lambda: steered_with(client) == ["Blue."]), "counted as cannot hold: the way of today"
    assert [o["op"] for o in client.ops] == ["hold", "withdraw"], "and what it may still get comes back"
    assert "held" not in journal_states(tmp_path, B) and row(sess, B)["state"] != "held"
    client.says("two")
    settled(sess, client, gate)
    assert client.model.count("Blue.") == 1


def test_a_hold_order_goes_stale_before_the_daemon_stops_waiting(tmp_path):
    sess, client, gate = holding(tmp_path)
    before = chat_journal.now_ms()
    send(sess, "Blue.", B)
    assert held(sess, B)
    by = client.ops[0]["by"]
    assert before < by <= chat_journal.now_ms() + 1000 * acp_chat.ChatSession.HOLD_ANSWER_S / 2, \
        "later than this the extension refuses it, and the daemon still waits"
    client.says("two")
    settled(sess, client, gate)


def test_an_answer_that_comes_too_late_changes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(acp_chat.ChatSession, "HOLD_ANSWER_S", 0.1)
    sess, client, gate = holding(tmp_path)
    client.late = 0.3
    client.on_steer = lambda text: time.sleep(0.6)  # its late "held" comes while it steers the way of today
    send(sess, "Blue.", B)
    assert wait_for(lambda: steered_with(client) == ["Blue."])
    assert wait_for(lambda: [o["op"] for o in client.ops] == ["hold", "withdraw"] and not client.kept)
    time.sleep(0.5)  # the late "held" and "withdrawn" are read now
    assert "held" not in journal_states(tmp_path, B) and row(sess, B)["state"] != "held"
    client.says("two")
    settled(sess, client, gate)
    assert client.model.count("Blue.") == 1 and released_with(client) == []


def test_an_order_that_does_not_go_steers_as_before(tmp_path):
    sess, client, gate = holding(tmp_path)
    client.control = lambda op, timeout=2.0: False  # a full or closed pipe (`ACPClient.control`)
    send(sess, "Blue.", B)
    assert wait_for(lambda: steered_with(client) == ["Blue."])
    client.says("two")
    settled(sess, client, gate)
    assert client.model.count("Blue.") == 1


def test_held_when_the_agents_process_ends_it_never_arrived_and_can_go_again(tmp_path):
    sess, client, gate = holding(tmp_path)
    client.fails, client.dies = RuntimeError("the agent's process has ended"), True
    send(sess, "Blue.", B)
    assert held(sess, B)
    sess._client_alive = lambda: False
    gate.set()
    assert sess.wait_idle(5)
    assert row(sess, B) == {"state": "lost", "attempt": 1, "reason": "restarted"}
    assert sess.message_op("withdraw", B)["ok"] is True
    sess.close()
    assert "Blue." not in client.model


def test_a_restart_of_the_daemon_while_one_is_held(tmp_path):
    sess, client, gate = holding(tmp_path)
    send(sess, "Blue.", B)
    assert held(sess, B)
    sess._journal.do("write_open")
    kill(sess)
    gate.set()
    again = start(tmp_path, Holding())
    assert row(again, B) == {"state": "lost", "attempt": 1, "reason": "restarted"}, "never with the agent: as one that waited"
    assert again.message_op("withdraw", B)["ok"] is True
    again.close()


def test_a_restart_after_it_went_in_never_sends_it_again(tmp_path):
    sess, client, gate = holding(tmp_path)
    send(sess, "Blue.", B)
    assert held(sess, B)
    client.release()
    assert wait_for(lambda: said(tmp_path, B))
    client.says("two")
    sess._journal.do("write_open")
    kill(sess)
    gate.set()
    again = start(tmp_path, Holding())
    assert row(again, B) == {"state": "ended", "attempt": 1, "reason": "answered"}
    assert again.prompt("Blue.", mode="queue", origin="operator", message_id=B, steer=True)["duplicate"] is True
    again.close()
    assert client.model.count("Blue.") == 1


def test_the_ledger_keeps_the_books_held_then_given(tmp_path):
    sess, client, gate = holding(tmp_path)
    send(sess, "Blue.", B)
    assert held(sess, B)
    on_disk = lambda: next(r for r in json.loads((tmp_path / "state" / delivery.FILENAME).read_text())["messages"] if r["id"] == B)  # noqa: E731
    assert on_disk()["steer"]["held"] is True and on_disk()["steer"]["arrived"] is False
    client.release()
    assert wait_for(lambda: on_disk()["steer"]["arrived"] is True)
    assert on_disk()["steer"]["held"] is False
    client.says("two")
    settled(sess, client, gate)


# ── the extension itself ──────────────────────────────────────────────────


def test_the_extension_holds_gives_and_gives_back():
    import shutil
    import subprocess
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    import os
    read, write = os.pipe()
    env = {**os.environ, "MC_CHAT_CONTROL_FD": str(read), "MC_TEST_ORDERS_FD": str(write)}
    try:
        node = subprocess.Popen(["node", str(HERE / "test_mc_chat_ext_hold.mjs")], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, env=env, pass_fds=(read, write), stdin=subprocess.DEVNULL)
    finally:
        os.close(read)
        os.close(write)  # only the test has it now: its end is the end of the pipe
    out, _ = node.communicate(timeout=60)
    assert node.returncode == 0, out


def test_the_orders_have_a_pipe_of_their_own_and_the_answers_come_on_the_reports(tmp_path):
    import acp_client
    import time
    code = ("import os,sys,json\n"
            "out=int(os.environ['MC_CHAT_REPORT_FD']); inp=os.fdopen(int(os.environ['MC_CHAT_CONTROL_FD']),'rb')\n"
            "import time\n"
            "os.write(out,b'{\"type\":\"stored\",\"id\":\"e-1\"}\\n'); time.sleep(0.3)\n"
            "os.write(out,b'{\"type\":\"holds\"}\\n')\n"
            "for line in inp:\n"
            "    o=json.loads(line); os.write(out,(json.dumps({'type':'hold','id':o['id'],'state':'held','n':len(o['text'])})+'\\n').encode())\n")
    got, client = [], acp_client.ACPClient(command=[sys.executable, "-c", code], cwd=str(tmp_path),
                                           report_hook="ignored.mjs")
    assert client.holds is False
    client.on_report(got.append)
    client._ensure_process()
    assert wait_for(lambda: any(r.get("type") == "stored" for r in got))
    assert client.holds is False, "another report says nothing about holding"
    assert wait_for(lambda: client.holds is True), "it said so itself"
    big = "x" * 300_000
    assert client.control({"op": "hold", "session": "s", "id": "m1", "text": "blue"}) is True
    assert client.control({"op": "hold", "session": "s", "id": "m2", "text": big}) is True
    assert wait_for(lambda: [(r["id"], r["n"]) for r in got if r.get("type") == "hold"] == [("m1", 4), ("m2", 300_000)])
    client.close()
    assert client.holds is False and client.control({"op": "stop", "session": "s"}) is False
    time.sleep(0.05)


def test_without_the_extension_there_is_no_pipe_for_orders(tmp_path):
    import acp_client
    code = "import os,sys\nprint(os.environ.get('MC_CHAT_CONTROL_FD','none'), file=sys.stderr)\nsys.stdin.read()\n"
    client = acp_client.ACPClient(command=[sys.executable, "-c", code], cwd=str(tmp_path))
    client._ensure_process()
    assert client.holds is False and client.control({"op": "stop", "session": "s"}) is False
    client.close()


@pytest.mark.parametrize("child", ["reads nothing", "closes its end"])
def test_a_full_or_closed_pipe_never_holds_up_a_turn(tmp_path, child):
    """The order does not go within its time: none goes any more, and
    every message steers as before (`_hold` returns False)."""
    import acp_client
    end = "pass" if child == "reads nothing" else "os.close(int(os.environ['MC_CHAT_CONTROL_FD']))"
    code = ("import os,sys,time\n"
            f"{end}\n"
            "os.write(int(os.environ['MC_CHAT_REPORT_FD']), b'{\"type\":\"holds\"}\\n')\n"
            "sys.stdin.read()\n")
    client = acp_client.ACPClient(command=[sys.executable, "-c", code], cwd=str(tmp_path), report_hook="ignored.mjs")
    client.on_report(lambda r: None)
    client._ensure_process()
    assert wait_for(lambda: client.holds is True)
    started = time.monotonic()
    went = [client.control({"op": "hold", "session": "s", "id": f"m{n}", "text": "x" * 40_000}, timeout=0.3)
            for n in range(4)]
    assert False in went and time.monotonic() - started < 1.5, "a full pipe waits its time once, and no longer"
    assert client.holds is False and client.control({"op": "stop", "session": "s"}) is False
    client.close()


# ── found in review ───────────────────────────────────────────────────────


def test_a_stop_for_a_turn_that_is_over_leaves_a_held_one_alone(tmp_path):
    sess, client, gate = holding(tmp_path)
    send(sess, "Blue.", B)
    assert held(sess, B)
    assert sess.cancel(turn="t-gone") == {"ok": False, "error": "turn_over"}
    assert {"op": "stop", "session": "sid-1"} not in client.ops, "nothing was touched"
    assert row(sess, B)["state"] == "held"
    client.release()
    assert wait_for(lambda: said(tmp_path, B))
    client.says("two")
    settled(sess, client, gate)
    assert client.model.count("Blue.") == 1


def test_a_stop_for_a_turn_that_is_over_ends_a_held_one_it_names(tmp_path):
    sess, client, gate = holding(tmp_path)
    send(sess, "Blue.", B)
    assert held(sess, B)
    answer = sess.cancel(take_back=[B], turn="t-gone")
    assert answer["reason"] == "turn_over" and [w["messageId"] for w in answer["withdrawn"]] == [B], answer
    assert {"op": "stop", "session": "sid-1"} not in client.ops
    settled(sess, client, gate)
    assert "Blue." not in client.model


def test_a_take_back_answered_too_late_succeeds_the_next_time(tmp_path, monkeypatch):
    monkeypatch.setattr(acp_chat.ChatSession, "HOLD_ANSWER_S", 0.1)
    sess, client, gate = holding(tmp_path)
    send(sess, "Blue.", B)
    assert held(sess, B)
    client.late = 0.3
    assert sess.message_op("withdraw", B)["error"] == "hold_unknown"
    time.sleep(0.5)  # its "withdrawn" has come now
    client.late = 0.0
    again = sess.message_op("withdraw", B)
    assert again["ok"] is True and again["text"] == "Blue.", again
    settled(sess, client, gate)
    assert "Blue." not in client.model


def test_given_back_it_can_be_taken_back_at_once(tmp_path):
    sess, client, gate = holding(tmp_path)
    send(sess, "Blue.", B)
    assert held(sess, B)
    client.give_back()  # a step without a command ended; the turn goes on
    assert wait_for(lambda: row(sess, B)["state"] != "held")
    back = sess.message_op("withdraw", B)
    assert back["ok"] is True and back["text"] == "Blue.", back
    settled(sess, client, gate)
    assert "Blue." not in client.model


def test_held_after_all_and_given_before_the_withdraw_it_goes_in_once(tmp_path, monkeypatch):
    monkeypatch.setattr(acp_chat.ChatSession, "HOLD_ANSWER_S", 0.1)
    sess, client, gate = holding(tmp_path)
    client.stall = 0.15  # "held" comes after the daemon stopped waiting
    client.before_withdraw = client.release  # a command begins before the extension reads the withdraw
    send(sess, "Blue.", B)
    assert wait_for(lambda: said(tmp_path, B))
    time.sleep(0.3)
    assert steered_with(client) == [], "the extension gave it: not a second way"
    client.says("two")
    settled(sess, client, gate)
    assert client.model.count("Blue.") == 1



# ── second reading: a Stop and the steers that are not with the agent ─────


def test_a_stop_whose_order_does_not_go_still_takes_a_held_one_back(tmp_path):
    client = Holding(turns=[{"chunks": ["one "], "block": True, "stopReason": "cancelled"}])
    sess = start(tmp_path, client)
    send(sess, "Five files, red.", A)
    assert wait_for(lambda: "".join(sess._full_text) == "one ")
    send(sess, "Blue.", B)
    assert held(sess, B)
    client.control = lambda op, timeout=2.0: False  # the pipe is closed or full
    answer = sess.cancel(take_back=True)
    assert [(w["messageId"], w["text"]) for w in answer["withdrawn"]] == [(B, "Blue.")], answer
    assert sess.wait_idle(5)
    sess.close()


def test_a_stop_right_after_sending_takes_back_the_one_whose_hold_is_on_its_way(tmp_path):
    client = Holding(turns=[{"chunks": ["one "], "block": True, "stopReason": "cancelled"}])
    sess = start(tmp_path, client)
    send(sess, "Five files, red.", A)
    assert wait_for(lambda: "".join(sess._full_text) == "one ")
    client.stall = 0.3  # "held" is on its way when Stop is pressed
    send(sess, "Blue.", B)
    assert wait_for(lambda: client.ops)
    answer = sess.cancel(take_back=True)
    assert [(w["messageId"], w["text"]) for w in answer["withdrawn"]] == [(B, "Blue.")], answer
    assert sess.wait_idle(5)
    sess.close()
    assert "Blue." not in client.model


def test_two_given_back_in_one_step_run_in_the_order_they_were_sent(tmp_path):
    sess, client, gate = holding(tmp_path)
    client.turns.extend([{"chunks": ["b"]}, {"chunks": ["c"]}])
    send(sess, "Blue.", B)
    assert held(sess, B)
    send(sess, "Green.", C)
    assert held(sess, C)
    client.give_back()  # a step without a command ended
    gate.set()
    assert wait_for(lambda: len(prompts(client)) == 3, 5) and sess.wait_idle(5)
    sess.close()
    assert prompts(client)[1:] == ["Blue.", "Green."]
