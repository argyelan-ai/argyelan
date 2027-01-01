"""ADR-129 §8: the four device routes a chat's place may reach through the
place guard — exact rules, the ``mc.place_device_run`` body rule, the audit
log, the door's 404 pass-through, and the home network still being shut.

The backend routes land in their own part; here the guard is proven to let
exactly these four through (the fake MC answers 404 for now) and nothing else.
"""
from __future__ import annotations

import base64
import json
import uuid

import pytest

from app.egress_proxy import body_filters, codes, place_policy as pp
from app.egress_proxy.binding import Credential
from app.egress_proxy.body_filters import BODY_FILTERS, BodyRefused
from app.egress_proxy.policy import Request, decide
from app.egress_proxy.strict_json import dumps_canonical
from tests.egress_proxy_harness import http_request
from tests.test_place_guard import A, MODEL_A, PLACEHOLDER, TOKEN_A, connect, entry, place_world

DEVICES = "/api/v1/chat-record/agent/me/place/devices"
RUN = DEVICES + "/run"
RUNS = DEVICES + "/runs/{run_id}"


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _policy():
    return pp.place_policy(A, Credential(f"Bearer {TOKEN_A}"), MODEL_A[0], MODEL_A[1], None)


def _run_doc(**over):
    doc = {
        "id": str(uuid.uuid4()),
        "device": "windows-pc",
        "why": _b64(b"read the service log"),
        "script": _b64(b"Get-Service Spooler"),
    }
    doc.update(over)
    return doc


def _run(raw):
    if not isinstance(raw, bytes):
        raw = json.dumps(raw).encode("utf-8")
    return BODY_FILTERS["mc.place_device_run"](raw, model="m")


def _run_refused(raw):
    with pytest.raises(BodyRefused) as exc:
        _run(raw)
    return exc.value.code


def _decide(method: str, target: str, body: bytes = b"", headers=()):
    hs = [("host", "x"), *headers]
    return decide(Request(method=method, target=target, headers=hs, body=body), _policy())


def _not_found():
    async def handler(req, r) -> None:
        body = b'{"detail":"Not Found"}'
        await r.head(404, [("content-type", "application/json"), ("content-length", str(len(body)))])
        await r.data(body)
        await r.end()
    return handler


# ── the four rules ───────────────────────────────────────────────────────


def test_mc_rules_hold_exactly_the_four_device_routes():
    rules = {r.path: r for r in pp.PLACE_PROFILE.upstreams["mc"].rules if "/place/devices" in r.path}
    assert set(rules) == {
        DEVICES,
        RUN,
        DEVICES + "/runs/{run_id}",
        DEVICES + "/runs/{run_id}/stop",
    }
    assert {r.method for r in rules.values() if r.path == DEVICES} == {"GET"}
    assert {r.method for r in rules.values() if r.path == RUN} == {"POST"}
    assert {r.method for r in rules.values() if r.path == DEVICES + "/runs/{run_id}"} == {"GET"}
    assert {r.method for r in rules.values() if r.path == DEVICES + "/runs/{run_id}/stop"} == {"POST"}
    for rule in rules.values():
        assert rule.query == frozenset() and rule.stream is False
        assert rule.params == ((("run_id", "uuid"),) if "{run_id}" in rule.path else ())
    assert rules[RUN].body == "mc.place_device_run"
    assert rules[DEVICES].body is None
    assert rules[DEVICES + "/runs/{run_id}"].body is None
    assert rules[DEVICES + "/runs/{run_id}/stop"].body is None
    assert pp.PLACE_PROFILE.upstreams["mc"].limits.max_request_body == 8192


def test_rules_are_hashable_and_params_reject_unknown_kind_or_missing_name():
    from app.egress_proxy.profile import ProfileError, parse_profile

    for rule in pp.PLACE_PROFILE.upstreams["mc"].rules:
        assert hash(rule) is not None

    raw_doc = json.loads(pp.PLACE_PROFILE_RAW)
    rules = raw_doc["upstreams"]["mc"]["rules"]
    base = len(rules)
    rules.append({"method": "GET", "path": "/x/{item}", "params": {"item": "unknown"}})
    with pytest.raises(ProfileError):
        parse_profile(json.dumps(raw_doc).encode())
    rules.pop()
    rules.append({"method": "GET", "path": "/x/{item}", "params": {"other": "uuid"}})
    with pytest.raises(ProfileError):
        parse_profile(json.dumps(raw_doc).encode())
    rules.pop()
    rules[-1] = {**rules[-1], "refusals": "made_up"}
    with pytest.raises(ProfileError):
        parse_profile(json.dumps(raw_doc).encode())
    assert len(rules) == base


def test_the_four_routes_pass_and_a_query_or_a_fifth_route_does_not():
    run_id = str(uuid.uuid4())
    doc = _run_doc()
    body = dumps_canonical(doc)
    assert _decide("GET", "/mc" + DEVICES).decision == "allow"
    assert _decide("POST", "/mc" + RUN, body, [("content-type", "application/json")]).decision == "allow"
    assert _decide("GET", f"/mc{DEVICES}/runs/{run_id}").decision == "allow"
    assert _decide("POST", f"/mc{DEVICES}/runs/{run_id}/stop").decision == "allow"
    # no query anywhere
    assert _decide("GET", "/mc" + DEVICES + "?x=1").reason == codes.QUERY_DENIED
    # a fifth route, another method, an extra segment
    assert _decide("GET", "/mc" + DEVICES + "/extra").reason == codes.ROUTE_DENIED
    assert _decide("DELETE", "/mc" + DEVICES).reason == codes.METHOD_DENIED
    assert _decide("POST", "/mc" + DEVICES).reason == codes.METHOD_DENIED
    assert _decide("GET", "/mc" + RUN).reason == codes.METHOD_DENIED
    # the stop route takes no body
    assert _decide("POST", f"/mc{DEVICES}/runs/{run_id}/stop", b"{}",
                   [("content-type", "application/json")]).reason == codes.BODY_NOT_ALLOWED


@pytest.mark.parametrize("run_id", [
    "not-a-uuid",
    "11111111-2222-3333-4444-5555555555555",
    "11111111-2222-3333-4444-55555555555g",
    "../11111111-2222-3333-4444-555555555555",
    "11111111-2222-3333-4444-555555555555/..",
    "11111111-2222-3333-4444-555555555555/x",
    "",
])
def test_run_id_must_be_one_uuid_segment(run_id):
    for target in (f"/mc{DEVICES}/runs/{run_id}", f"/mc{DEVICES}/runs/{run_id}/stop"):
        method = "POST" if target.endswith("/stop") else "GET"
        d = _decide(method, target)
        assert d.decision == "refuse" and d.plan is None, (target, d.reason)


@pytest.mark.parametrize("suffix", ["%2f", "%2F", "%2e%2e", "%2E%2E", "..", ".", "a%2Fb"])
def test_run_id_with_a_slash_or_dot_segment_is_refused_encoded_too(suffix):
    run_id = "11111111-2222-3333-4444-555555555555" + suffix
    for target in (f"/mc{DEVICES}/runs/{run_id}", f"/mc{DEVICES}/runs/{run_id}/stop"):
        method = "POST" if target.endswith("/stop") else "GET"
        d = _decide(method, target)
        assert d.decision == "refuse" and d.plan is None, (target, d.reason)


# ── the body rule ────────────────────────────────────────────────────────


def test_body_rule_rebuilds_the_checked_request():
    doc = _run_doc()
    doc["id"] = doc["id"].upper()
    out = json.loads(_run(json.dumps(doc).encode()).body)
    assert out == {
        "id": doc["id"].lower(),
        "device": "windows-pc",
        "why": doc["why"],
        "script": doc["script"],
    }
    empty_id = str(uuid.uuid4())
    empty = json.loads(_run({"id": empty_id, "device": "windows-pc",
                             "why": _b64(b""), "script": _b64(b"")}).body)
    assert empty == {"id": empty_id, "device": "windows-pc", "why": "", "script": ""}


def test_why_and_script_limits_are_inclusive_at_200_and_5600_bytes():
    assert _run(_run_doc(why=_b64(b"w" * 200))) is not None
    assert _run(_run_doc(script=_b64(b"s" * 5600))) is not None
    assert _run_refused(_run_doc(why=_b64(b"w" * 201))) == codes.BODY_INVALID
    assert _run_refused(_run_doc(script=_b64(b"s" * 5601))) == codes.BODY_INVALID


def test_base64_must_be_standard_canonical_padded_utf8():
    assert _run(_run_doc(why=_b64("héllo".encode()), script=_b64("日本語".encode()))) is not None
    bad = [
        _b64(b"\xff\xfe"),                  # not UTF-8
        _b64(b"hi")[:-1],                   # missing padding
        _b64(b"hi") + "=",                  # extra padding
        base64.urlsafe_b64encode(b"\xff\xff").decode(),  # another alphabet (`_`)
        base64.urlsafe_b64encode(b"\xfb\xff").decode(),  # another alphabet (`-`)
        _b64(b"hi") + "\n",                 # newline
        " " + _b64(b"hi"),                  # whitespace
        _b64(b"hi") + "!",                  # non-alphabet character
        "aGl=",                             # non-canonical trailing bits
    ]
    for value in bad:
        assert _run_refused(_run_doc(why=value)) == codes.BODY_INVALID, value
        assert _run_refused(_run_doc(script=value)) == codes.BODY_INVALID, value


def test_duplicate_keys_unknown_keys_types_and_missing_fields_are_refused():
    doc = _run_doc()
    raw = dumps_canonical(doc)
    second = raw[:-1] + b',"script":"' + _b64(b"other").encode() + b'"}'
    assert _run_refused(second) == codes.BODY_DUPLICATE_KEY
    assert _run_refused({**doc, "extra": 1}) == codes.BODY_UNKNOWN_KEY
    for missing in ("id", "device", "why", "script"):
        broken = {k: v for k, v in doc.items() if k != missing}
        assert _run_refused(broken) == codes.BODY_INVALID, missing
    for field, value in (("id", 1), ("device", ["windows-pc"]), ("why", None), ("script", True)):
        assert _run_refused({**doc, field: value}) == codes.BODY_INVALID, field
    assert _run_refused({**doc, "id": "not-a-uuid"}) == codes.BODY_INVALID
    for slug in ("", "windows pc", "windows/pc", "../windows", "windows.pc", "a" * 65, "windows\npc"):
        assert _run_refused({**doc, "device": slug}) == codes.BODY_INVALID, slug
    for slug in ("windows-pc", "a", "box_1", "A" * 64):
        assert _run({**doc, "device": slug}) is not None


def test_the_largest_allowed_run_body_fits_the_eight_kib_limit():
    doc = {
        "id": str(uuid.uuid4()),
        "device": "d" * 64,
        "why": _b64(b"w" * 200),
        "script": _b64(b"s" * 5600),
    }
    raw = dumps_canonical(doc)
    assert len(raw) <= 8192
    out = BODY_FILTERS["mc.place_device_run"](raw, model="m").body
    assert len(out) <= 8192
    d = _decide("POST", "/mc" + RUN, raw, [("content-type", "application/json")])
    assert d.decision == "allow" and d.plan is not None and len(d.plan.body) <= 8192


# ── through the door ─────────────────────────────────────────────────────


async def test_the_door_lets_the_four_device_routes_through_to_mc_404_and_no_fifth():
    run_id = str(uuid.uuid4())
    doc = _run_doc()
    body = dumps_canonical(doc)
    cases = [
        ("GET", "/mc" + DEVICES, b""),
        ("POST", "/mc" + RUN, body),
        ("GET", f"/mc{DEVICES}/runs/{run_id}", b""),
        ("POST", f"/mc{DEVICES}/runs/{run_id}/stop", b""),
    ]
    async with place_world(mc=_not_found()) as w:
        for method, target, payload in cases:
            headers = [("host", "x")]
            if payload:
                headers.append(("content-type", "application/json"))
            r = await w.send(http_request(method, target, headers, payload), method=method)
            assert r.status == 404, (target, r.status, r.body)
        got = w.mc.requests
        assert [req.method for req in got] == ["GET", "POST", "GET", "POST"]
        assert [req.target for req in got] == [
            DEVICES, RUN, f"{DEVICES}/runs/{run_id}", f"{DEVICES}/runs/{run_id}/stop",
        ]
        assert all(dict(req.headers)["authorization"] == f"Bearer {TOKEN_A}" for req in got)
        forwarded = json.loads(got[1].body)
        assert forwarded == {
            "id": doc["id"], "device": doc["device"], "why": doc["why"], "script": doc["script"],
        }
        before = len(got)
        r = await w.send(http_request("GET", "/mc" + DEVICES + "/extra", [("host", "x")]))
        assert r.status == 403 and r.json() == {"error": codes.ROUTE_DENIED}
        assert len(w.mc.requests) == before
        # a body on the stop route is refused before it reaches MC
        r = await w.send(http_request("POST", f"/mc{DEVICES}/runs/{run_id}/stop",
                                      [("host", "x"), ("content-type", "application/json")], b"{}"),
                         method="POST")
        assert r.status == 400 and r.json() == {"error": codes.BODY_NOT_ALLOWED}
        assert len(w.mc.requests) == before
        # a malformed run_id never reaches MC
        for bad in ("not-a-uuid", f"{run_id}%2F", f"../{run_id}"):
            r = await w.send(http_request("GET", f"/mc{DEVICES}/runs/{bad}", [("host", "x")]))
            assert r.status in (400, 403)
        assert len(w.mc.requests) == before


async def test_the_audit_log_and_guard_logs_never_contain_why_or_script():
    why = "WHY-CANARY-5f9a1c"
    script = "SCRIPT-CANARY-8e2b7d"
    doc = _run_doc(why=_b64(why.encode()), script=_b64(script.encode()))
    body = dumps_canonical(doc)
    async with place_world(mc=_not_found()) as w:
        r = await w.send(http_request("POST", "/mc" + RUN,
                                      [("host", "x"), ("content-type", "application/json")], body),
                         method="POST")
        assert r.status == 404
        w.guard.audit.flush(2)
        audit_text = w.audit_path.read_text(encoding="utf-8") if w.audit_path.exists() else ""
        stdout = w.stdout.getvalue().decode("utf-8")
        log = w.log.getvalue().decode("utf-8")
        encoded_why, encoded_script = _b64(why.encode()), _b64(script.encode())
        for blob in (audit_text, stdout, log, json.dumps(w.lines())):
            assert why not in blob
            assert script not in blob
            assert encoded_why not in blob and encoded_script not in blob
            assert "CANARY" not in blob
            assert '"why"' not in blob and '"script"' not in blob
        lines = [x for x in w.lines() if x.get("kind") == "mc"]
        assert len(lines) == 1  # the place guard writes one line per request
        assert lines[0]["path"] == "/mc" + RUN and lines[0]["verdict"] == "allow"
        assert lines[0]["status"] == 404 and lines[0]["reason"] == codes.UPSTREAM_ERROR


async def test_port_22_and_a_home_address_stay_shut_after_the_change():
    async with place_world() as w:
        # the new route is open, yet the internet door is unchanged
        assert (await w.send(http_request("GET", "/mc" + DEVICES, [("host", "x")]))).status == 200
        attempts = [
            connect("example.com:22"),
            connect("10.0.0.10:22"),
            connect("10.0.0.10:443"),
            http_request("GET", "http://10.0.0.10/", [("host", "10.0.0.10")]),
            http_request("GET", "http://10.0.0.5:80/", [("host", "10.0.0.5:80")]),
        ]
        for data in attempts:
            r = await w.send(data)
            assert r.status == 403, (data, r.status, r.json())
        assert w.dials == []


def test_device_routes_belong_to_a_place_token_only():
    from app import sealed_routes as sr

    routes = {
        ("GET", DEVICES),
        ("POST", RUN),
        ("GET", DEVICES + "/runs/{run_id}"),
        ("POST", DEVICES + "/runs/{run_id}/stop"),
    }
    assert routes <= set(sr.PLACE_TOKEN_ROUTES)
    assert not (routes & set(sr.SEALED_ROUTE_ALLOWLIST))


async def test_a_place_device_route_refuses_an_agent_token(client, make_agent):
    from fastapi import Depends, FastAPI
    from httpx import ASGITransport, AsyncClient
    from sqlmodel.ext.asyncio.session import AsyncSession

    from app.auth import generate_agent_token
    from app.database import get_session
    from app.scopes import Scope, require_place
    from tests.conftest import test_engine

    raw, token_hash = generate_agent_token()
    await make_agent(name=f"DeviceAgent-{uuid.uuid4().hex[:6]}", agent_runtime="manual",
                     agent_token_hash=token_hash, scopes=[Scope.CHAT_SESSION.value])
    app = FastAPI()

    async def endpoint(place=Depends(require_place())):
        return {}

    routes = [
        ("GET", DEVICES),
        ("POST", RUN),
        ("GET", DEVICES + "/runs/{run_id}"),
        ("POST", DEVICES + "/runs/{run_id}/stop"),
    ]
    for method, path in routes:
        app.add_api_route(path, endpoint, methods=[method])

    async def _session():
        async with AsyncSession(test_engine, expire_on_commit=False) as s:
            yield s

    app.dependency_overrides[get_session] = _session
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        for method, path in routes:
            concrete = path.replace("{run_id}", str(uuid.uuid4()))
            resp = await c.request(method, concrete, headers={"Authorization": f"Bearer {raw}"})
            assert resp.status_code == 403, (method, path, resp.status_code)
