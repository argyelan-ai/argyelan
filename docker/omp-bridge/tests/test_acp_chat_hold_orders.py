"""Orders of events around a Stop and a held message, with 250 random ones (from a review)."""
import random
import threading
import time

import pytest

import acp_chat
from test_acp_chat_hold import A, B, C, Holding, held, holding, prompts, released_with, row, said, send, settled, start, wait_for, steered_with

STOPS = [{"chunks": ["one "], "block": True, "stopReason": "cancelled"}, {"chunks": ["b"]}, {"chunks": ["c"]}, {"chunks": ["d"]}]


def running(tmp_path):
    client = Holding(turns=[dict(t) for t in STOPS])
    sess = start(tmp_path, client)
    send(sess, "Five files, red.", A)
    assert wait_for(lambda: "".join(sess._full_text) == "one ")
    return sess, client


@pytest.mark.parametrize("why", ["the order did not go", "its answer comes late", "it gave it just before, said late"])
@pytest.mark.parametrize("take_back", [True, False])
def test_given_to_omp_around_a_stop_the_extension_did_not_answer(tmp_path, monkeypatch, why, take_back):
    """A command begins between the Stop's wait and the abort: omp has it, keeps
    it over the abort and gives it to the model with the next prompt."""
    monkeypatch.setattr(acp_chat.ChatSession, "HOLD_ANSWER_S", 0.2)
    sess, client = running(tmp_path)
    send(sess, "Blue.", B)
    assert held(sess, B)
    real_control, real_cancel = client.control, client.cancel
    if why == "the order did not go":
        client.control = lambda op, timeout=2.0: False
    elif why == "its answer comes late":
        client.control = lambda op, timeout=2.0: True  # written, not read yet
    else:
        client.late = 0.5
        client.release()
    def cancel(sid):
        if why != "it gave it just before, said late":
            client.release()
        return real_cancel(sid)
    client.cancel = cancel
    answer = sess.cancel(take_back=take_back)
    assert sess.wait_idle(5)
    client.control, client.cancel = real_control, real_cancel
    time.sleep(0.6)
    send(sess, "Green.", C)
    assert wait_for(lambda: "Green." in client.model) and sess.wait_idle(5)
    sess.close()
    n = client.model.count("Blue.")
    if take_back:
        assert [w["messageId"] for w in answer["withdrawn"]] == [B]
        assert n == 0, f"shown as taken back, and the agent read it: {client.model}"
    else:
        assert n == 1, f"twice: {client.model}"


def test_a_stop_after_the_pipe_closed_takes_a_held_one_back(tmp_path):
    sess, client = running(tmp_path)
    send(sess, "Blue.", B)
    assert held(sess, B)
    client.holds = False  # an order before did not go: the pipe is closed (`ACPClient.holds`)
    answer = sess.cancel(take_back=True)
    assert sess.wait_idle(5)
    state = row(sess, B)
    sess.close()
    assert "Blue." not in client.model
    assert [w["messageId"] for w in answer.get("withdrawn", [])] == [B], (answer, state)


@pytest.mark.parametrize("seed", range(250))
def test_two_held_in_any_order(tmp_path, seed):
    rnd = random.Random(seed)
    sess, client = running(tmp_path)
    send(sess, "Blue.", B); send(sess, "Green.", C)
    if rnd.random() < .7:
        assert held(sess, B) and held(sess, C)
    client.late = rnd.choice([0, 0, .005, .03])
    got = {}
    lock = threading.Lock()  # the extension has one thread
    rc, rr = client.control, client.release
    def control(op, timeout=2.0):
        with lock:
            return rc(op, timeout)
    client.control = control
    def release():
        with lock:
            if not client.stopped:
                rr()
    def reads():
        release(); client.reads()
    stop_kw = rnd.choice([{"take_back": True}, {}, {"take_back": [B], "others": [C]}, {"take_back": [C], "others": []}])
    acts = [lambda: got.update(b=sess.message_op("withdraw", B)), lambda: got.update(c=sess.message_op("withdraw", C)),
            rnd.choice([release, reads]), lambda: got.update(stop=sess.cancel(**stop_kw)), client.give_back]
    rnd.shuffle(acts)
    acts = acts[: rnd.randint(2, 5)]
    ts = [threading.Thread(target=lambda f=f, d=rnd.choice([0, 0, .002, .01]): (time.sleep(d), f())) for f in acts]
    [t.start() for t in ts]; [t.join(8) for t in ts]
    assert not any(t.is_alive() for t in ts)
    if "stop" not in got:
        sess.cancel()
    assert sess.wait_idle(8)
    client.release = client.reads = type(client).reads.__get__(client)
    send(sess, "Last.", "d" * 8 + "-0000-4000-8000-000000000004")
    assert wait_for(lambda: "Last." in client.model, 5) and sess.wait_idle(5)
    taken = {w["messageId"] for w in (got.get("stop") or {}).get("withdrawn", [])}
    lost = set((got.get("stop") or {}).get("lost", []))
    for key, mid, text in (("b", B, "Blue."), ("c", C, "Green.")):
        n, r = client.model.count(text), row(sess, mid)
        back = mid in taken or (got.get(key) or {}).get("ok") is True
        info = (seed, text, n, r, back, mid in lost, got, client.model)
        assert n <= 1, info
        assert not (back and n), info
        assert n == 1 or back or r["state"] in ("queued", "lost") or r.get("reason") in ("withdrawn", "cancelled", "not_answered"), info
        if n == 0 and not back:
            assert r["state"] == "lost" or mid in lost or r.get("reason") == "not_answered", info
    sess.close()


def test_without_holding_a_steer_in_flight_at_the_stop_is_not_read_later(tmp_path):
    """The way without holding: omp had it, a Stop; the session is dropped, so the model never gets it later."""
    sess, client = running(tmp_path)
    client.holds = False
    send(sess, "Blue.", B)
    assert wait_for(lambda: steered_with(client) == ["Blue."])
    sess.cancel(take_back=True); assert sess.wait_idle(5)
    send(sess, "Green.", C); assert wait_for(lambda: "Green." in client.model) and sess.wait_idle(5)
    sess.close(); assert "Blue." not in client.model
