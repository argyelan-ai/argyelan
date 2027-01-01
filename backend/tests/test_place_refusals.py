"""ADR-129 §8 / ADR-121 §8: allow-listed JSON refusals from MC through the
real place guard server.

A refused run or install must reach the chat with the contract's reason and
status, but only as a new body built from the guard's own constants: strict
JSON, small declared length, no chunking, no raw byte or header copied.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from app.egress_proxy import codes
from tests.egress_proxy_harness import http_request
from tests.test_place_guard import place_world

REPO = Path(__file__).resolve().parents[2]
DEVICES = "/api/v1/chat-record/agent/me/place/devices"
INSTALL = "/api/v1/chat-record/agent/me/place/install"
SETTINGS = "/api/v1/chat-record/agent/me/place/settings"

DEVICE_CODES = {
    "devices_off": 409,
    "device_unknown": 404,
    "run_unknown": 404,
    "id_conflict": 409,
    "asked": 409,
    "declined": 409,
    "window_over": 409,
    "locked": 409,
    "busy": 409,
    "not_ready": 409,
    "no_key": 409,
    "unreachable": 503,
    "has_redaction": 422,
    "too_long": 422,
    "bad_request": 422,
}
DEVICE_OK_EXTRA = {
    "window_over": {"asked": True},
    "unreachable": {"why": "off"},
}
PERSON_CODES = {
    "setup_word_invalid": 404,
    "https_needed": 409,
    "bad_host_key": 422,
    "name_taken": 409,
    "device_known": 409,
    "device_access_first": 409,
    "visit_over": 409,
}
INSTALL_CODES = {
    "places_off": 409,
    "bad_name": 422,
    "too_many": 422,
    "none": 422,
    "install_running": 409,
    "place_not_on": 409,
    "status_unreachable": 409,
    "host_disk_low": 409,
    "docker_disk_low": 409,
    "layer_over_limit": 409,
    "disk_unknown": 409,
    "ended": 409,
}
TOKEN = "TOKEN-REFUSAL-c0ffee-never-reaches-chat"


def _answer(state: dict):
    async def handler(req, r) -> None:
        status = state["status"]
        if state.get("mode") == "raw":
            await r.raw(state["raw"])
            return
        headers = [("content-type", state.get("content_type", "application/json"))]
        if state.get("mode") == "chunked":
            headers.append(("transfer-encoding", "chunked"))
            headers.extend(state.get("headers", []))
            await r.head(status, headers)
            for part in state["parts"]:
                await r.data(part)
            await r.end()
            return
        body = state["body"]
        headers.append(("content-length", str(state.get("length", len(body)))))
        headers.extend(state.get("headers", []))
        await r.head(status, headers)
        await r.data(body)
        await r.end()
    return handler


def _detail(source_key: str, reason: str, extra: dict | None = None, **more) -> bytes:
    detail = {source_key: reason}
    detail.update(extra or {})
    detail.update(more)
    return json.dumps({"detail": detail}, separators=(",", ":")).encode()


async def _send_device(w, state: dict, status: int, body: bytes, **extra):
    state.clear()
    state.update({"status": status, "body": body, **extra})
    resp = await w.send(http_request("GET", "/mc" + DEVICES, [("host", "x")]))
    assert resp.complete
    return resp


async def _send_install(w, state: dict, status: int, body: bytes, **extra):
    state.clear()
    state.update({"status": status, "body": body, **extra})
    payload = b'{"packages":["jq"]}'
    resp = await w.send(http_request("POST", "/mc" + INSTALL,
                                     [("host", "x"), ("content-type", "application/json")], payload),
                         method="POST")
    assert resp.complete
    return resp


def _fixed(status: int) -> dict:
    return {"error": codes.UPSTREAM_ERROR, "status": status}


async def test_every_device_code_arrives_with_its_status_and_built_body():
    state: dict = {}
    async with place_world(mc=_answer(state)) as w:
        for code, status in DEVICE_CODES.items():
            extra = DEVICE_OK_EXTRA.get(code, {})
            resp = await _send_device(w, state, status, _detail("reason", code, extra))
            assert resp.status == status, code
            assert resp.json() == {"detail": {"reason": code, **extra}}, code
            assert resp.body == json.dumps({"detail": {"reason": code, **extra}},
                                           separators=(",", ":")).encode(), code
            assert TOKEN not in resp.body.decode()


async def test_every_install_code_arrives_and_the_cli_finds_its_sentence():
    sys.path.insert(0, str(REPO / "scripts" / "mc-cli"))
    from mc_cli import commands
    from mc_cli.errors import ClientError

    state: dict = {}
    async with place_world(mc=_answer(state)) as w:
        for code, status in INSTALL_CODES.items():
            resp = await _send_install(w, state, status, _detail("code", code))
            assert resp.status == status, code
            assert resp.json() == {"detail": {"reason": code}}, code
            err = ClientError(f"HTTP {resp.status} POST x: {resp.body.decode()}")
            assert commands._install_refusal(err) == commands._INSTALL_SAY[code], code


@pytest.mark.parametrize("set_kind", ["device", "install"])
async def test_wrong_status_unknown_reason_and_person_codes_fall_back_to_the_fixed_text(set_kind):
    state: dict = {}
    source_key = "reason" if set_kind == "device" else "code"
    send = _send_device if set_kind == "device" else _send_install
    codes_map = DEVICE_CODES if set_kind == "device" else INSTALL_CODES
    async with place_world(mc=_answer(state)) as w:
        # unknown reason
        resp = await send(w, state, 409, _detail(source_key, "made_up"))
        assert resp.status == 409 and resp.json() == _fixed(409)
        # wrong status for a known code (another allowed status and one outside)
        for code, status in codes_map.items():
            for wrong in (400, 422 if status != 422 else 409):
                resp = await send(w, state, wrong, _detail(source_key, code))
                assert resp.status == wrong and resp.json() == _fixed(wrong), (code, wrong)
        # person-page codes on a device route are not part of its set
        if set_kind == "device":
            for code, status in PERSON_CODES.items():
                resp = await send(w, state, status, _detail("reason", code))
                assert resp.status == status and resp.json() == _fixed(status), code


async def test_every_device_code_arrives_wrong_body_statuses_and_extras():
    state: dict = {}
    async with place_world(mc=_answer(state)) as w:
        # optional fields: why only for unreachable and only the four words;
        # asked only a bool (window_over).
        for why in ("off", "closed", "refused", "changed"):
            resp = await _send_device(w, state, 503,
                                      _detail("reason", "unreachable", {"why": why}))
            assert resp.json() == {"detail": {"reason": "unreachable", "why": why}}
        for asked in (True, False):
            resp = await _send_device(w, state, 409,
                                      _detail("reason", "window_over", {"asked": asked}))
            assert resp.json() == {"detail": {"reason": "window_over", "asked": asked}}
        for bad in ({"why": "elsewhere"}, {"why": 1}, {"asked": "yes"}, {"asked": 1}):
            resp = await _send_device(w, state, 409,
                                      _detail("reason", "window_over", bad))
            assert resp.json() == {"detail": {"reason": "window_over"}}, bad
        # the same where the reason does take it: only one of the four words, never MC's own text
        for bad in ("elsewhere", TOKEN, "OFF", "off ", 1, None, ["off"], {"off": "off"}):
            resp = await _send_device(w, state, 503, _detail("reason", "unreachable", {"why": bad}))
            assert resp.status == 503 and resp.json() == {"detail": {"reason": "unreachable"}}, bad
            assert TOKEN not in resp.raw.decode("latin-1")
        # unknown keys are dropped; no token ever reaches the chat
        body = _detail("reason", "busy", {"second": TOKEN, "why": TOKEN,
                                           "asked": TOKEN, "script": TOKEN}, other=TOKEN)
        resp = await _send_device(w, state, 409, body)
        assert resp.json() == {"detail": {"reason": "busy"}}
        assert TOKEN not in resp.body.decode()


@pytest.mark.parametrize("set_kind", ["device", "install"])
async def test_tokens_in_every_part_stay_out(set_kind):
    state: dict = {}
    send = _send_device if set_kind == "device" else _send_install
    key = "reason" if set_kind == "device" else "code"
    async with place_world(mc=_answer(state)) as w:
        # token in reason (unknown code)
        resp = await send(w, state, 409, _detail(key, TOKEN))
        assert resp.status == 409 and resp.json() == _fixed(409)
        assert TOKEN not in resp.body.decode()
        # token in a second key (dropped)
        resp = await send(w, state, 409, _detail(key, "busy" if set_kind == "device" else "install_running",
                                                 {"second": TOKEN}))
        assert TOKEN not in resp.body.decode()
        # token in a response header (injected allowed and unknown headers)
        resp = await send(w, state, 409,
                          _detail(key, "busy" if set_kind == "device" else "install_running"),
                          headers=[("cache-control", TOKEN), ("x-token", TOKEN), ("set-cookie", TOKEN)])
        assert TOKEN not in resp.raw.decode("latin-1")
        assert {n for n, _ in resp.headers} <= {"content-type", "content-length", "connection"}
        # token in broken JSON
        resp = await send(w, state, 409, ('{"detail":{"' + key + '":"busy","x":"' + TOKEN + '"').encode())
        assert resp.json() == _fixed(409)
        assert TOKEN not in resp.body.decode()
        # duplicate keys in strict JSON
        dup = ('{"detail":{"' + key + '":"busy"' +
               ',"' + key + '":"busy"}}').encode()
        resp = await send(w, state, 409, dup)
        assert resp.json() == _fixed(409)
        # token in 5 KB (over the 4 KB cap)
        big = ('{"detail":{"' + key + '":"busy","x":"' + TOKEN + '","pad":"' +
               "x" * 5000 + '"}}').encode()
        resp = await send(w, state, 409, big)
        assert resp.json() == _fixed(409)
        assert TOKEN not in resp.body.decode()
        # token in a chunked body (fixed text, not read as a refusal)
        state.clear()
        state.update({"status": 409, "mode": "chunked",
                      "parts": [('{"detail":{"' + key + '":"busy","x":"').encode(),
                                TOKEN.encode(), b'"}}']})
        payload = b'{"packages":["jq"]}' if set_kind == "install" else b""
        headers = [("host", "x")]
        if payload:
            headers.append(("content-type", "application/json"))
        target = "/mc" + (INSTALL if set_kind == "install" else DEVICES)
        resp = await w.send(http_request("POST" if set_kind == "install" else "GET",
                                         target, headers, payload),
                            method="POST" if set_kind == "install" else "GET")
        assert resp.complete and resp.json() == _fixed(409)
        assert TOKEN not in resp.body.decode()
        # a normal refusal still works after all of that, on a clean close
        resp = await send(w, state, 409,
                          _detail(key, "busy" if set_kind == "device" else "install_running"))
        assert resp.complete and resp.status == 409
        assert resp.json() == {"detail": {"reason": "busy" if set_kind == "device" else "install_running"}}
        assert dict(resp.headers).get("connection") == "close"


async def test_content_type_no_length_and_non_refusal_statuses_stay_as_today():
    state: dict = {}
    async with place_world(mc=_answer(state)) as w:
        code = _detail("reason", "busy")
        # not JSON
        resp = await _send_device(w, state, 409, code, content_type="text/plain")
        assert resp.json() == _fixed(409)
        # no Content-Length: raw close-delimited answer
        state.clear()
        state.update({"status": 409, "mode": "raw",
                      "raw": b"HTTP/1.1 409 Conflict\r\ncontent-type: application/json\r\n"
                             b"connection: close\r\n\r\n" + code})
        resp = await w.send(http_request("GET", "/mc" + DEVICES, [("host", "x")]))
        assert resp.complete and resp.json() == _fixed(409)
        # 401/403/3xx/500 other than 503 stay exactly as before
        for status, fixed_body in (
            (401, {"error": codes.UPSTREAM_AUTH_FAILED, "status": 401}),
            (403, {"error": codes.UPSTREAM_FORBIDDEN, "status": 403}),
            (500, _fixed(500)),
        ):
            resp = await _send_device(w, state, status, b'{"detail":{"reason":"busy"}}')
            assert resp.status == status and resp.json() == fixed_body, status
        resp = await _send_device(w, state, 302, b'{"detail":{"reason":"busy"}}')
        assert resp.status == 502 and resp.json() == {"error": codes.REDIRECT_REFUSED}
        # a route without a refusal set still replaces a 409 byte for byte as before
        state.clear()
        state.update({"status": 409, "body": _detail("code", "places_off")})
        resp = await w.send(http_request("GET", "/mc" + SETTINGS, [("host", "x")]))
        assert resp.status == 409 and resp.json() == _fixed(409)
        state.clear()
        state.update({"status": 409, "body": _detail("code", "places_off")})
        resp = await w.send(http_request("GET", "/mc" + INSTALL, [("host", "x")]))
        assert resp.status == 409 and resp.json() == _fixed(409)


async def test_optional_fields_are_dropped_when_the_reason_does_not_take_them():
    state: dict = {}
    async with place_world(mc=_answer(state)) as w:
        for reason, status in (("busy", 409), ("bad_request", 422)):
            resp = await _send_device(w, state, status,
                                      _detail("reason", reason, {"why": "off", "asked": True}))
            assert resp.json() == {"detail": {"reason": reason}}, reason
        resp = await _send_device(w, state, 409,
                                  _detail("reason", "window_over", {"why": "off", "asked": True}))
        assert resp.json() == {"detail": {"reason": "window_over", "asked": True}}
        resp = await _send_device(w, state, 503,
                                  _detail("reason", "unreachable", {"why": "off", "asked": True}))
        assert resp.json() == {"detail": {"reason": "unreachable", "why": "off"}}


async def test_an_answer_that_breaks_off_or_drips_gets_the_fixed_text_soon(monkeypatch):
    import asyncio
    import time

    from app.egress_proxy import server

    assert server.REFUSAL_BODY_S <= 2
    monkeypatch.setattr(server, "REFUSAL_BODY_S", 0.3)
    drip = False

    async def handler(req, r) -> None:
        await r.raw(b"HTTP/1.1 409 Conflict\r\ncontent-type: application/json\r\ncontent-length: 60\r\n\r\n"
                    b'{"detail":{"reason":"busy"')
        while drip:
            await asyncio.sleep(0.05)
            await r.raw(b" ")

    async with place_world(mc=handler) as w:
        for drip in (False, True):
            began = time.monotonic()
            resp = await w.send(http_request("GET", "/mc" + DEVICES, [("host", "x")]))
            assert resp.complete and resp.status == 409 and resp.json() == _fixed(409), drip
            assert time.monotonic() - began < 1.5, drip


async def test_every_device_route_says_why():
    """The stop and the look at a run too, not only the list."""
    run = DEVICES + "/runs/3f0e8d0a-5f5d-4c55-9d53-0d6a5f6b7c11"
    body = json.dumps({"id": "3f0e8d0a-5f5d-4c55-9d53-0d6a5f6b7c11", "device": "pc", "why": "eA==",
                       "script": "eA=="}).encode()
    state: dict = {"status": 409, "body": _detail("reason", "busy")}
    async with place_world(mc=_answer(state)) as w:
        for method, path, sent in (("GET", DEVICES, b""), ("POST", DEVICES + "/run", body),
                                   ("GET", run, b""), ("POST", run + "/stop", b"")):
            headers = [("host", "x")] + ([("content-type", "application/json")] if sent else [])
            resp = await w.send(http_request(method, "/mc" + path, headers, sent), method=method)
            assert resp.json() == {"detail": {"reason": "busy"}}, (method, path)


def test_the_guard_knows_every_word_an_install_is_refused_with():
    """Against the services, not against a copy: a new word there must come here too."""
    import re

    from app.egress_proxy.refusals import INSTALL_CODES as known
    from app.services import place_disk, place_install

    words = {"places_off"}
    words |= set(re.findall(r'(?:InstallRefused|refuse)\("([a-z_]+)"\)', Path(place_install.__file__).read_text()))
    words |= {v for k, v in vars(place_disk).items()
              if k.isupper() and isinstance(v, str) and re.fullmatch(r"[a-z]+(_[a-z]+)+", v)}
    assert words >= {"bad_name", "install_running", "ended", "host_disk_low", "disk_unknown"}
    assert words <= {code for code, _status in known}
