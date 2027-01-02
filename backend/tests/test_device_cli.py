"""``mc device`` as a real process against a played HTTP server.

Every command test runs ``python -m mc_cli device …`` (or another verb for the
client retry rule) as its own process; no fake client class. The server is on
loopback; no connection to a documentation address.
"""
from __future__ import annotations

import base64
import http.server
import json
import os
import pty
import signal
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
CLI_ENV = str(REPO / "scripts" / "mc-cli")
PLACE = "/api/v1/chat-record/agent/me/place/devices"
RUN = PLACE + "/run"
RUNS = PLACE + "/runs/"


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _decode(raw: bytes) -> str:
    return raw.decode("utf-8", errors="replace")


def _json(status: int, doc: dict):
    return status, json.dumps(doc).encode("utf-8"), {"Content-Type": "application/json"}


def _running(run_id: str):
    return {"id": run_id, "device": "pc", "state": "running", "reason": None,
            "exitCode": None, "seconds": None, "output": None, "cut": False, "masked": 0}


def _done(run_id: str, *, state="ok", reason=None, exit_code=0, output=""):
    return {"id": run_id, "device": "pc", "state": state, "reason": reason,
            "exitCode": exit_code, "seconds": 1, "output": output, "cut": False, "masked": 0}


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_a):
        pass

    def _handle(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = None
        owner = self.server.owner
        owner.requests.append((self.command, self.path, body, raw))
        answer = owner.responder(self.command, self.path, body, raw)
        if answer == "drop":
            self.close_connection = True
            try:
                self.connection.close()
            except OSError:
                pass
            return
        status, payload, headers = answer
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        try:
            self.wfile.write(payload)
        except OSError:
            pass

    do_GET = _handle
    do_POST = _handle


class Played:
    def __init__(self, responder):
        self.responder = responder
        self.requests: list[tuple[str, str, dict | None, bytes]] = []
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.server.owner = self
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        try:
            self.server.shutdown()
            self.server.server_close()
        finally:
            self.thread.join(timeout=2)


@contextmanager
def played(responder):
    server = Played(responder)
    try:
        yield server
    finally:
        server.close()


def _env(server: Played, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        **os.environ,
        "PYTHONPATH": CLI_ENV,
        "MC_API_URL": server.url,
        "MC_AGENT_TOKEN": "test-token",
        "MC_CLI_MAX_RETRIES": "3",
        "MC_CLI_RETRY_BACKOFF": "0.001",
        "MC_DEVICE_POLL_S": "0.01",
        "MC_DEVICE_TOTAL_S": "5",
    }
    env.pop("MC_CONTEXT_ENV_PATH", None)
    if extra:
        env.update(extra)
    return env


def _run(server: Played, argv: list[str], *, extra: dict[str, str] | None = None,
         input_data: bytes | None = None, timeout: float = 8):
    return subprocess.run(
        [sys.executable, "-m", "mc_cli", *argv],
        env=_env(server, extra), input=input_data, stdin=subprocess.DEVNULL if input_data is None else None,
        capture_output=True, timeout=timeout,
    )


def _out(proc) -> str:
    return _decode(proc.stdout) + _decode(proc.stderr)


@pytest.fixture(autouse=True)
def _short_timeout():
    yield


# ── the run: wire, polling, stdin, lengths ─────────────────────────────────


def test_run_generated_uuid_base64_polls_prints_output_and_exit_code():
    answers = []
    holder = {}

    def responder(method, path, body, raw):
        answers.append((method, path, body))
        if method == "POST":
            holder["id"] = body["id"]
            return _json(202, _running(body["id"]))
        return _json(200, _done(holder["id"], exit_code=7, output="café\n"))

    with played(responder) as server:
        proc = _run(server, ["device", "run", "pc", "--why", "résumé", "--", "Get-Date"])
    assert proc.returncode == 7, _out(proc)
    assert "café" in _decode(proc.stdout)
    assert answers and answers[0][0] == "POST" and answers[0][1] == RUN
    body = answers[0][2]
    assert uuid.UUID(body["id"]) and body["device"] == "pc"
    assert base64.b64decode(body["why"]).decode() == "résumé"
    assert base64.b64decode(body["script"]).decode() == "Get-Date"
    assert len(answers) == 2 and answers[1][0] == "GET"
    assert answers[1][1] == RUNS + body["id"]


def test_run_stdin_strips_bom_and_uses_utf8():
    seen = []

    def responder(method, path, body, raw):
        seen.append(body)
        if method == "POST":
            return _json(202, _running(body["id"]))
        return _json(200, _done(seen[0]["id"], output="ok\n"))

    with played(responder) as server:
        proc = _run(server, ["device", "run", "pc", "--why", "w"],
                    input_data=b"\xef\xbb\xbf" + "Get-Date é".encode("utf-8"))
    assert proc.returncode == 0, _out(proc)
    assert base64.b64decode(seen[0]["script"]).decode("utf-8") == "Get-Date é"


def test_run_stdin_isatty_errors_before_reading():
    def responder(method, path, body, raw):
        return _json(200, {})

    master, slave = pty.openpty()
    try:
        with played(responder) as server:
            proc = subprocess.run(
                [sys.executable, "-m", "mc_cli", "device", "run", "pc", "--why", "w"],
                env=_env(server), stdin=slave, capture_output=True, timeout=3,
            )
    finally:
        os.close(master)
        os.close(slave)
    assert proc.returncode != 0 and server.requests == []
    assert "script" in _out(proc).lower()


def test_run_lengths_checked_in_utf8_before_any_request():
    OK = "é" * 2800          # 5600 bytes
    TOO = "é" * 2800 + "a"   # 5601 bytes

    ids = []

    def responder(method, path, body, raw):
        if method == "POST":
            ids.append(body["id"])
            return _json(202, _running(body["id"]))
        return _json(200, _done(ids[-1], output=""))

    with played(responder) as server:
        good = _run(server, ["device", "run", "pc", "--why", "é" * 100, "--", OK])
        assert good.returncode == 0, _out(good)
        ok_body = server.requests[0][2]
        assert len(base64.b64decode(ok_body["why"])) == 200
        assert len(base64.b64decode(ok_body["script"])) == 5600
        before = len(server.requests)
        too = _run(server, ["device", "run", "pc", "--why", "w", "--", TOO])
        assert too.returncode == 1 and "5600" in _out(too)
        long_why = _run(server, ["device", "run", "pc", "--why", "é" * 101, "--", "s"])
        assert long_why.returncode == 1 and "200" in _out(long_why)
        assert len(server.requests) == before


def test_run_cut_and_mask_are_one_line():
    ids = []

    def responder(method, path, body, raw):
        if method == "POST":
            ids.append(body["id"])
            return _json(202, _running(body["id"]))
        doc = _done(ids[-1], output="out\n")
        doc.update(cut=True, masked=2)
        return _json(200, doc)

    with played(responder) as server:
        proc = _run(server, ["device", "run", "pc", "--why", "w", "--", "s"])
    assert proc.returncode == 0
    lines = _decode(proc.stdout).splitlines()
    assert any("out" in line for line in lines)
    note = [line for line in lines if "cut" in line.lower() and "mask" in line.lower()]
    assert len(note) == 1


def test_run_exit_codes_over_255_become_one():
    ids = []

    def responder(method, path, body, raw):
        if method == "POST":
            ids.append(body["id"])
            return _json(202, _running(body["id"]))
        return _json(200, _done(ids[-1], exit_code=70000))

    with played(responder) as server:
        proc = _run(server, ["device", "run", "pc", "--why", "w", "--", "s"])
    assert proc.returncode == 1


# ── end sentences: every reason of the contract table ──────────────────────


END_CASES = [
    ("unknown", "not_ended", "nobody saw how it ended"),
    ("unknown", "connection_lost", "look at its result on the device before running it again"),
    ("unknown", "restarted", "the script may have run wholly or in part"),
    ("stopped", "stopped", "stopped"),
    ("stopped", "time_limit", "600 seconds"),
    ("stopped", "window_over", "window"),
    ("stopped", "locked", "locked"),
    ("failed", "no_job", "nothing ran"),
    ("failed", "not_sent", "nothing ran"),
]


@pytest.mark.parametrize("state, reason, phrase", END_CASES)
def test_end_reason_prints_its_sentence(state, reason, phrase):
    ids = []

    def responder(method, path, body, raw):
        if method == "POST":
            ids.append(body["id"])
            return _json(202, _running(body["id"]))
        return _json(200, _done(ids[-1], state=state, reason=reason, exit_code=None))

    with played(responder) as server:
        proc = _run(server, ["device", "run", "pc", "--why", "w", "--", "s"])
    assert proc.returncode == 1
    text = _out(proc)
    assert phrase in text.lower(), text
    assert "Traceback" not in text


def test_unknown_end_reason_prints_its_bare_word():
    ids = []

    def responder(method, path, body, raw):
        if method == "POST":
            ids.append(body["id"])
            return _json(202, _running(body["id"]))
        return _json(200, _done(ids[-1], state="unknown", reason="weird-reason", exit_code=None))

    with played(responder) as server:
        proc = _run(server, ["device", "run", "pc", "--why", "w", "--", "s"])
    assert proc.returncode == 1
    assert "weird-reason" in _out(proc)
    assert "Traceback" not in _out(proc)


def test_stop_uses_the_same_end_sentence():
    def responder(method, path, body, raw):
        if method == "POST" and path.startswith(RUNS):
            return _json(200, _done("r", state="unknown", reason="connection_lost", exit_code=None))
        return _json(200, {})

    with played(responder) as server:
        proc = _run(server, ["device", "stop", str(uuid.uuid4())])
    assert proc.returncode == 0
    assert "look at its result on the device before running it again" in _out(proc).lower()


# ── refusals: sentences, exit 75, exactly once ─────────────────────────────


REFUSALS = [
    ("asked", 409, "asked", "Say one sentence about it and end your turn."),
    ("window_over", 409, "window", "Say one sentence about it and end your turn."),
    ("declined", 409, "said no", "Say one sentence about it and end your turn."),
    ("locked", 409, "Settings › Devices", ""),
    ("busy", 409, "minute", ""),
    ("not_ready", 409, "Settings › Devices", ""),
    ("no_key", 409, "Settings › Devices", ""),
]


@pytest.mark.parametrize("reason, status, phrase, suffix", REFUSALS)
def test_refusal_sentence_exit_75_and_single_request(reason, status, phrase, suffix):
    def responder(method, path, body, raw):
        return _json(status, {"detail": {"reason": reason}})

    with played(responder) as server:
        proc = _run(server, ["device", "run", "pc", "--why", "w", "--", "s"])
    assert proc.returncode == 75, _out(proc)
    text = _out(proc)
    assert phrase.lower() in text.lower(), text
    if suffix:
        assert text.rstrip().endswith(suffix), text
    assert len(server.requests) == 1
    assert "Traceback" not in text


@pytest.mark.parametrize("why, words", [
    ("off", "off or not in the network"),
    ("closed", "without SSH"),
    ("refused", "does not accept the key"),
    ("changed", "another host key"),
])
def test_unreachable_names_the_reason_and_stops_the_loop(why, words):
    def responder(method, path, body, raw):
        return _json(503, {"detail": {"reason": "unreachable", "why": why}})

    with played(responder) as server:
        proc = _run(server, ["device", "run", "pc", "--why", "w", "--", "s"])
    assert proc.returncode == 75
    text = _out(proc)
    assert words in text
    assert "person" in text.lower() and "not try again in a loop" in text.lower()
    assert len(server.requests) == 1


def test_busy_tells_the_chat_how_often_not_a_loop():
    def responder(method, path, body, raw):
        return _json(409, {"detail": {"reason": "busy"}})

    with played(responder) as server:
        proc = _run(server, ["device", "run", "pc", "--why", "w", "--", "s"])
    text = _out(proc)
    assert proc.returncode == 75
    assert "try again in a minute" in text.lower() and "few times" in text.lower()
    assert "tries again later" not in text.lower()


def test_unknown_refusal_prints_status_and_start_of_text():
    def responder(method, path, body, raw):
        return 409, b'{"detail":{"reason":"new_one","x":"start-of-body"}}', {"Content-Type": "application/json"}

    with played(responder) as server:
        proc = _run(server, ["device", "run", "pc", "--why", "w", "--", "s"])
    text = _out(proc)
    assert proc.returncode == 1
    assert "409" in text and "new_one" in text
    assert "tries again later" not in text.lower()
    assert "Traceback" not in text


def test_http_500_plain_answer_prints_status_and_start_of_text():
    def responder(method, path, body, raw):
        return 500, b"boom-start", {"Content-Type": "text/plain"}

    with played(responder) as server:
        proc = _run(server, ["device", "list"], extra={"MC_CLI_MAX_RETRIES": "1"})
        started = _run(server, ["device", "run", "pc", "--why", "w", "--", "s"], extra={"MC_CLI_MAX_RETRIES": "1"})
    text = _out(proc)
    assert proc.returncode == 1
    assert "500" in text and "boom-start" in text
    # Whatever stands before Argyelan may answer for it after the script was taken.
    assert started.returncode == 1 and "script may have run" in _out(started)
    assert "tries again later" not in text.lower()
    assert "Traceback" not in text


# ── client repetition: only device says same_twice ─────────────────────────


def test_device_repeats_a_lost_connection_with_the_same_id_and_install_does_not():
    posts = []

    def device_answer(method, path, body, raw):
        if method == "POST":
            posts.append(body["id"])
            if len(posts) == 1:
                return "drop"
            return _json(202, _running(body["id"]))
        return _json(200, _done(posts[0], output="ok\n"))

    with played(device_answer) as server:
        proc = _run(server, ["device", "run", "pc", "--why", "w", "--", "s"])
    assert proc.returncode == 0, _out(proc)
    assert len(posts) == 2 and posts[0] == posts[1]

    installs = []

    def install_answer(method, path, body, raw):
        installs.append(method)
        if len(installs) == 1:
            return "drop"
        return _json(200, {"state": "done", "packages": ["jq"], "seconds": 0, "output": ""})

    with played(install_answer) as server:
        proc = _run(server, ["install", "jq"])
    assert proc.returncode != 0
    assert len(installs) == 1
    assert "Traceback" not in _out(proc)


def test_5xx_plain_answer_still_repeats_three_times():
    posts = []

    def responder(method, path, body, raw):
        posts.append(method)
        return 500, b"boom", {"Content-Type": "text/plain"}

    with played(responder) as server:
        proc = _run(server, ["install", "jq"])
    assert proc.returncode != 0 and len(posts) == 3
    assert "Traceback" not in _out(proc)


# ── connection lost while running: keep asking until 660 s ─────────────────


def test_state_polling_survives_a_server_that_is_away_then_returns():
    gets = []

    def responder(method, path, body, raw):
        if method == "POST":
            return _json(202, _running(body["id"]))
        gets.append(path)
        if len(gets) <= 4:
            return "drop"
        return _json(200, _done("x", output="back\n"))

    with played(responder) as server:
        began = time.monotonic()
        proc = _run(server, ["device", "run", "pc", "--why", "w", "--", "s"],
                    extra={"MC_CLI_MAX_RETRIES": "1", "MC_DEVICE_TOTAL_S": "5"})
        elapsed = time.monotonic() - began
    assert proc.returncode == 0, _out(proc)
    assert "back" in _decode(proc.stdout)
    assert len(gets) == 5
    assert elapsed < 3


def test_polling_gives_up_at_the_deadline_with_the_true_sentence():
    def responder(method, path, body, raw):
        if method == "POST":
            return _json(202, _running(body["id"]))
        return "drop"

    with played(responder) as server:
        began = time.monotonic()
        proc = _run(server, ["device", "run", "pc", "--why", "w", "--", "s"],
                    extra={"MC_CLI_MAX_RETRIES": "1", "MC_DEVICE_TOTAL_S": "0.15",
                           "MC_DEVICE_POLL_S": "0.02"})
        elapsed = time.monotonic() - began
    text = _out(proc)
    assert proc.returncode == 1
    assert "connection is lost" in text.lower()
    assert "script may have run" in text.lower() and "look at the device first" in text.lower()
    assert "same run" not in text.lower()
    assert elapsed < 3


def test_post_failing_after_its_tries_says_the_same():
    posts = []

    def responder(method, path, body, raw):
        posts.append(method)
        return "drop"

    with played(responder) as server:
        proc = _run(server, ["device", "run", "pc", "--why", "w", "--", "s"],
                    extra={"MC_CLI_MAX_RETRIES": "2"})
    text = _out(proc)
    assert proc.returncode == 1
    assert len(posts) == 2
    assert "connection is lost" in text.lower()
    assert "script may have run" in text.lower() and "look at the device first" in text.lower()


# ── parser, stop uuid, signals ─────────────────────────────────────────────


def test_parser_accepts_why_before_or_after_and_cuts_at_first_double_dash():
    scripts = []

    def responder(method, path, body, raw):
        if method == "POST":
            scripts.append(base64.b64decode(body["script"]).decode())
            return _json(202, _running(body["id"]))
        return _json(200, _done(scripts[-1], output=""))

    with played(responder) as server:
        for argv in (
            ["device", "run", "--why", "w", "pc", "--", "Get-Date"],
            ["device", "run", "pc", "--why", "w", "--", "Get-Date x"],
        ):
            proc = _run(server, argv)
            assert proc.returncode == 0, _out(proc)
    assert scripts == ["Get-Date", "Get-Date x"]


@pytest.mark.parametrize("behind", [[], ["Remove-Item", "my files"]])
def test_parser_double_dash_takes_exactly_one_argument(behind):
    """Two would be joined without the quotes the shell took away: another path."""
    def responder(method, path, body, raw):
        return _json(200, {})

    with played(responder) as server:
        proc = _run(server, ["device", "run", "pc", "--why", "w", "--", *behind],
                    input_data=b"Get-Date")
    assert proc.returncode != 0 and server.requests == []
    assert "Traceback" not in _out(proc)


def test_parser_without_double_dash_has_no_script_positional():
    def responder(method, path, body, raw):
        return _json(200, {})

    with played(responder) as server:
        proc = _run(server, ["device", "run", "pc", "--why", "w", "Get-Date"],
                    input_data=b"")
    assert proc.returncode != 0 and server.requests == []


def test_stop_non_uuid_is_usage_error_before_any_request():
    def responder(method, path, body, raw):
        return _json(200, {})

    with played(responder) as server:
        proc = _run(server, ["device", "stop", "not-a-uuid"])
    assert proc.returncode != 0 and server.requests == []
    assert "UUID" in _out(proc) and "Traceback" not in _out(proc)


@pytest.mark.parametrize("sig, expected", [(signal.SIGINT, 130), (signal.SIGTERM, 143)])
@pytest.mark.parametrize("phase", ["polling", "first_answer"])
def test_signals_send_stop_with_same_id_and_exit_code(sig, expected, phase):
    seen = threading.Event()
    release_first = threading.Event()
    body_id = {}

    def responder(method, path, body, raw):
        if method == "POST" and path == RUN:
            body_id["id"] = body["id"]
            seen.set()
            if phase == "first_answer":
                release_first.wait(timeout=5)
            return _json(202, _running(body["id"]))
        if method == "POST" and path.endswith("/stop"):
            return _json(200, _done(body_id.get("id", "x"), state="stopped", reason="stopped",
                                    exit_code=None))
        return _json(200, _done(body_id.get("id", "x"), output=""))

    extra = {"MC_DEVICE_POLL_S": "5" if phase == "polling" else "0.01"}
    with played(responder) as server:
        proc = subprocess.Popen(
            [sys.executable, "-m", "mc_cli", "device", "run", "pc", "--why", "w", "--", "s"],
            env=_env(server, extra), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            assert seen.wait(timeout=3)
            time.sleep(0.05)
            proc.send_signal(sig)
            out, err = proc.communicate(timeout=3)
        finally:
            release_first.set()
            if proc.poll() is None:
                proc.kill()
    text = _decode(out) + _decode(err)
    assert proc.returncode == expected, text
    stop = [req for req in server.requests if req[0] == "POST" and req[1].endswith("/stop")]
    assert stop and stop[0][1] == RUNS + body_id["id"] + "/stop"
    assert "Traceback" not in text


@pytest.mark.parametrize("status, doc, says", [
    (409, {"detail": {"reason": "devices_off"}}, "switch is off"),
    (404, {"detail": {"reason": "run_unknown"}}, "no such run"),
    (401, {"detail": "Invalid place token"}, "HTTP 401"),
    (200, ["not a run"], "something else than a run"),
])
def test_a_no_after_the_start_never_sounds_as_if_nothing_ran(status, doc, says):
    ids = []

    def responder(method, path, body, raw):
        if method == "POST":
            ids.append(body["id"])
            return _json(202, _running(body["id"]))
        return _json(status, doc)

    with played(responder) as server:
        proc = _run(server, ["device", "run", "pc", "--why", "w", "--", "s"])
    text = _out(proc)
    assert proc.returncode == 1 and says in text
    assert "may have run" in text and f"mc device stop {ids[0]}" in text


def test_too_many_questions_at_the_door_are_asked_again():
    gets = []

    def responder(method, path, body, raw):
        if method == "POST":
            return _json(202, _running(body["id"]))
        gets.append(path)
        if len(gets) < 3:
            return _json(429, {"error": "egress_rate_limited"})
        return _json(200, _done("r", exit_code=4))

    with played(responder) as server:
        proc = _run(server, ["device", "run", "pc", "--why", "w", "--", "s"])
    assert proc.returncode == 4 and len(gets) == 3


def test_a_stop_that_does_not_arrive_is_said():
    asked = threading.Event()

    def responder(method, path, body, raw):
        if method == "POST" and path == RUN:
            return _json(202, _running(body["id"]))
        asked.set()
        return _json(202, _running("r")) if method == "GET" else "drop"

    with played(responder) as server:
        proc = subprocess.Popen([sys.executable, "-m", "mc_cli", "device", "run", "pc", "--why", "w", "--", "s"],
                                env=_env(server), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        assert asked.wait(5)
        proc.send_signal(signal.SIGINT)
        text = _decode(proc.communicate(timeout=8)[0])
    assert proc.returncode == 130 and "stop did not reach Argyelan" in text and "mc device stop " in text


@pytest.mark.parametrize("argv, says", [
    (["device", "run", "pc", "--why", b"\xff", "--", "s"], "--why is not valid UTF-8"),
    (["device", "run", "caf\u00e9", "--why", "w", "--", "s"], "no device with that name"),
])
def test_what_the_door_could_not_read_is_said_before_sending(argv, says):
    def responder(method, path, body, raw):
        return _json(200, {})

    with played(responder) as server:
        proc = _run(server, argv)
    assert proc.returncode == 1 and server.requests == []
    assert says in _out(proc) and "Traceback" not in _out(proc)


def test_stop_says_what_became_of_a_run_that_was_over():
    def responder(method, path, body, raw):
        return _json(200, _done("r", exit_code=0))

    with played(responder) as server:
        proc = _run(server, ["device", "stop", str(uuid.uuid4())])
    assert proc.returncode == 0 and "The run is ok, exit code 0." in _out(proc)
