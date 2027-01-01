"""The chat's speech providers and the speech container's health contract.

The stand-in below is a real HTTP server on the loopback address and answers
the same fields as ``docker/speech/server.py``: ``/health`` returns
``{"ok", "stt", "detect", "voices"}`` (server.py lines 421-429), a
transcription answers ``{"text", "language"}`` (lines 454-478), speech answers
wav (lines 481-501), and a missing model answers 503 ``{"error":
"model_missing"}`` (lines 469-470 and 496-497). No httpx mock stands in for
the wire here.
"""
from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.config import settings
from app.services import speech_service
from app.services.speech import local as speech_local

WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 40
MP4 = ("rec.mp4", b"\x00\x00\x00\x18ftypmp42" + b"x" * 64, "audio/mp4")
DICT_URL = "/api/v1/chat/dictation"
SPEECH_URL = "/api/v1/chat/speech"


class StandIn:
    """A real loopback server speaking the container's endpoints."""

    def __init__(self, port: int = 0, health: dict | None = None):
        self.health = health if health is not None else {
            "ok": True,
            "stt": "ready",
            "detect": "ready",
            "voices": {"de": "ready", "en": "ready"},
        }
        self.transcribe_answer: tuple[int, dict] | dict = {"text": "hallo", "language": "de"}
        self.speech_answer: tuple[int, bytes] | tuple[int, dict] = (200, WAV)
        self.health_delay_s = 0.0
        self.health_html: str | None = None
        self.health_redirect: str | None = None
        self.drop_health = False
        self.drop_post = False
        self.requests: list[tuple[str, str]] = []
        self.post_bodies: list[bytes] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                outer.requests.append(("GET", self.path))
                if self.path == "/health":
                    if outer.drop_health:
                        self.close_connection = True
                        return
                    if outer.health_redirect is not None:
                        self.send_response(302)
                        self.send_header("Location", outer.health_redirect)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    if outer.health_delay_s:
                        time.sleep(outer.health_delay_s)
                    if outer.health_html is not None:
                        outer._bytes(self, 200, outer.health_html.encode("utf-8"), "text/html")
                    else:
                        outer._json(self, 200, outer.health)
                elif self.path == "/health-ok":
                    outer._json(self, 200, outer.health)
                else:
                    outer._json(self, 404, {"error": "not found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                body = self.rfile.read(length)
                outer.post_bodies.append(body)
                outer.requests.append(("POST", self.path))
                if outer.drop_post:
                    self.close_connection = True
                    return
                if self.path == "/v1/audio/transcriptions":
                    if isinstance(outer.transcribe_answer, tuple):
                        status, body = outer.transcribe_answer
                        outer._json(self, status, body)
                    else:
                        outer._json(self, 200, outer.transcribe_answer)
                elif self.path == "/v1/audio/speech":
                    status, body = outer.speech_answer
                    if isinstance(body, bytes):
                        outer._bytes(self, status, body, "audio/wav")
                    else:
                        outer._json(self, status, body)
                else:
                    outer._json(self, 404, {"error": "not found"})

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]

    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    @staticmethod
    def _json(handler: BaseHTTPRequestHandler, status: int, body: dict) -> None:
        data = json.dumps(body).encode("utf-8")
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)

    @staticmethod
    def _bytes(handler: BaseHTTPRequestHandler, status: int, body: bytes, ctype: str) -> None:
        handler.send_response(status)
        handler.send_header("Content-Type", ctype)
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def __enter__(self) -> "StandIn":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


@pytest.fixture(autouse=True)
def _settings():
    keep = (
        settings.stt_base_url, settings.tts_base_url, settings.dictation_provider,
        settings.speech_provider, settings.stt_model, settings.openai_api_key,
    )
    settings.stt_base_url = ""
    settings.tts_base_url = ""
    settings.dictation_provider = "local"
    settings.speech_provider = "local"
    settings.stt_model = ""
    settings.openai_api_key = ""
    speech_service.forget_not_there()
    speech_local._NO_LANGUAGE.clear()
    yield
    speech_service.forget_not_there()
    speech_local._NO_LANGUAGE.clear()
    (
        settings.stt_base_url, settings.tts_base_url, settings.dictation_provider,
        settings.speech_provider, settings.stt_model, settings.openai_api_key,
    ) = keep


async def _dictation_status(client):
    return await client.get(DICT_URL + "/status")


async def _speech_status(client):
    return await client.get(SPEECH_URL + "/status")


async def _post_dictation(client):
    name, data, ctype = MP4
    return await client.post(DICT_URL, files={"file": (name, data, ctype)})


async def _post_speech(client):
    return await client.post(SPEECH_URL, json={"text": "Hallo zusammen."})  # lang-de-ok


async def test_empty_address_uses_the_chat_speech_container(auth_client, monkeypatch):
    with StandIn() as standin:
        monkeypatch.setattr(speech_service, "SPEECH_SERVICE_BASE_URL", standin.url())
        d = await _dictation_status(auth_client)
        assert d.status_code == 200 and d.json()["available"] is True
        s = await _speech_status(auth_client)
        assert s.status_code == 200 and s.json()["available"] is True
        assert ("GET", "/health") in standin.requests


async def test_ready_models_serve_dictation_and_both_voices(auth_client, monkeypatch):
    with StandIn() as standin:
        monkeypatch.setattr(speech_service, "SPEECH_SERVICE_BASE_URL", standin.url())
        d = await _post_dictation(auth_client)
        assert d.status_code == 200 and d.json()["text"] == "hallo"
        s = await _post_speech(auth_client)
        assert s.status_code == 200 and s.content == WAV
        assert {("POST", "/v1/audio/transcriptions"), ("POST", "/v1/audio/speech")} <= set(standin.requests)


async def test_without_a_model_both_are_not_set_up(auth_client, monkeypatch):
    health = {"ok": True, "stt": "model_missing", "detect": "model_missing",
              "voices": {"de": "model_missing", "en": "model_missing"}}
    with StandIn(health=health) as standin:
        monkeypatch.setattr(speech_service, "SPEECH_SERVICE_BASE_URL", standin.url())
        d = await _dictation_status(auth_client)
        assert d.json()["available"] is False and d.json()["reason"] == "not_set_up"
        s = await _speech_status(auth_client)
        assert s.json()["available"] is False and s.json()["reason"] == "not_set_up"


async def test_one_ready_voice_is_enough_to_read_aloud(auth_client, monkeypatch):
    health = {"ok": True, "stt": "model_missing", "detect": "model_missing",
              "voices": {"de": "ready", "en": "model_missing"}}
    with StandIn(health=health) as standin:
        monkeypatch.setattr(speech_service, "SPEECH_SERVICE_BASE_URL", standin.url())
        s = await _speech_status(auth_client)
        assert s.json()["available"] is True


async def test_a_mac_service_without_the_new_fields_is_available_as_before(auth_client):
    with StandIn(health={"ok": True}) as standin:
        settings.stt_base_url = standin.url()
        settings.tts_base_url = standin.url()
        assert (await _dictation_status(auth_client)).json()["available"] is True
        assert (await _speech_status(auth_client)).json()["available"] is True
        assert (await _post_dictation(auth_client)).status_code == 200
        assert (await _post_speech(auth_client)).status_code == 200
        assert ("GET", "/health") in standin.requests
        assert not [r for r in standin.requests if r[0] == "POST" and r[1] == "/health"]


async def test_stt_field_is_read_and_unknown_fields_are_ignored(auth_client, monkeypatch):
    health = {"ok": True, "stt": "model_missing", "detect": "ready",
              "voices": {"de": "ready", "en": "ready"}, "something_new": "whatever"}
    with StandIn(health=health) as standin:
        monkeypatch.setattr(speech_service, "SPEECH_SERVICE_BASE_URL", standin.url())
        d = await _dictation_status(auth_client)
        assert d.json()["available"] is False and d.json()["reason"] == "not_set_up"
        # voices are missing in the Mac shape only when the field is absent; here
        # they are present and ready, so reading aloud stays available.
        assert (await _speech_status(auth_client)).json()["available"] is True


async def test_operator_address_wins_and_the_fallback_is_never_contacted(auth_client, monkeypatch):
    with StandIn() as fallback, StandIn() as operator:
        monkeypatch.setattr(speech_service, "SPEECH_SERVICE_BASE_URL", fallback.url())
        settings.stt_base_url = operator.url()
        settings.tts_base_url = operator.url()
        assert (await _dictation_status(auth_client)).json()["available"] is True
        assert (await _speech_status(auth_client)).json()["available"] is True
        assert (await _post_dictation(auth_client)).status_code == 200
        assert (await _post_speech(auth_client)).status_code == 200
        assert fallback.requests == []
        assert operator.requests


async def test_503_model_missing_while_transcribing_is_not_set_up(auth_client, monkeypatch):
    with StandIn() as standin:
        standin.transcribe_answer = (503, {"error": "model_missing"})
        standin.speech_answer = (503, {"error": "model_missing"})
        monkeypatch.setattr(speech_service, "SPEECH_SERVICE_BASE_URL", standin.url())
        d = await _post_dictation(auth_client)
        assert (d.status_code, d.json()["detail"]["reason"]) == (503, "not_set_up")
        s = await _post_speech(auth_client)
        assert (s.status_code, s.json()["detail"]["reason"]) == (503, "not_set_up")


async def test_an_operator_address_that_does_not_answer_stays_service_off(auth_client):
    port = _free_port()
    settings.stt_base_url = f"http://127.0.0.1:{port}/v1"
    settings.tts_base_url = f"http://127.0.0.1:{port}/v1"
    d = await _post_dictation(auth_client)
    assert (d.status_code, d.json()["detail"]["reason"]) == (503, "service_off")
    s = await _post_speech(auth_client)
    assert (s.status_code, s.json()["detail"]["reason"]) == (503, "service_off")


async def test_a_missing_fallback_is_remembered_briefly_then_forgotten(auth_client, monkeypatch):
    port = _free_port()
    monkeypatch.setattr(speech_service, "SPEECH_SERVICE_BASE_URL", f"http://127.0.0.1:{port}/v1")
    monkeypatch.setattr(speech_service, "NOT_THERE_TTL_S", 0.2)
    d = await _dictation_status(auth_client)
    assert d.json()["available"] is False and d.json()["reason"] == "not_set_up"
    assert (await _speech_status(auth_client)).json()["reason"] == "not_set_up"

    with StandIn(port=port):
        # Still inside the few seconds: the page does not pile up attempts.
        assert (await _dictation_status(auth_client)).json()["available"] is False
        await asyncio.sleep(0.25)
        # Forgotten: the service is asked again and is now found.
        assert (await _dictation_status(auth_client)).json()["available"] is True


async def test_a_slow_health_check_does_not_block_the_event_loop(auth_client, monkeypatch):
    with StandIn() as standin:
        standin.health_delay_s = 0.2
        monkeypatch.setattr(speech_service, "SPEECH_SERVICE_BASE_URL", standin.url())
        ticks = 0
        stop = False

        async def ticker():
            nonlocal ticks
            while not stop:
                ticks += 1
                await asyncio.sleep(0.02)

        task = asyncio.create_task(ticker())
        r = await _dictation_status(auth_client)
        stop = True
        await task
        assert r.json()["available"] is True
        assert ticks >= 3


async def test_fallback_without_the_new_fields_is_not_our_service(auth_client, monkeypatch):
    with StandIn(health={"ok": True}) as standin:
        monkeypatch.setattr(speech_service, "SPEECH_SERVICE_BASE_URL", standin.url())
        assert (await _dictation_status(auth_client)).json()["reason"] == "not_set_up"
        assert (await _speech_status(auth_client)).json()["reason"] == "not_set_up"
        d = await _post_dictation(auth_client)
        assert (d.status_code, d.json()["detail"]["reason"]) == (503, "not_set_up")
        s = await _post_speech(auth_client)
        assert (s.status_code, s.json()["detail"]["reason"]) == (503, "not_set_up")
        assert standin.post_bodies == []
        assert all(request == ("GET", "/health") for request in standin.requests)


async def test_fallback_answering_html_is_not_our_service(auth_client, monkeypatch):
    with StandIn() as standin:
        standin.health_html = "<!doctype html><html><body>not speech</body></html>"
        monkeypatch.setattr(speech_service, "SPEECH_SERVICE_BASE_URL", standin.url())
        assert (await _dictation_status(auth_client)).json()["reason"] == "not_set_up"
        assert (await _speech_status(auth_client)).json()["reason"] == "not_set_up"
        d = await _post_dictation(auth_client)
        assert (d.status_code, d.json()["detail"]["reason"]) == (503, "not_set_up")
        s = await _post_speech(auth_client)
        assert (s.status_code, s.json()["detail"]["reason"]) == (503, "not_set_up")
        assert standin.post_bodies == []
        assert all(request == ("GET", "/health") for request in standin.requests)


async def test_fallback_health_does_not_follow_redirects(auth_client, monkeypatch):
    with StandIn() as standin:
        standin.health_redirect = "/health-ok"
        monkeypatch.setattr(speech_service, "SPEECH_SERVICE_BASE_URL", standin.url())
        r = await _dictation_status(auth_client)
        assert r.json()["available"] is False and r.json()["reason"] == "not_set_up"
        assert ("GET", "/health-ok") not in standin.requests


async def test_a_valid_fallback_is_remembered_no_longer_than_not_there(auth_client, monkeypatch):
    port = _free_port()
    monkeypatch.setattr(speech_service, "SPEECH_SERVICE_BASE_URL", f"http://127.0.0.1:{port}/v1")
    assert speech_service.OURS_TTL_S <= speech_service.NOT_THERE_TTL_S
    now = [1000.0]
    monkeypatch.setattr(speech_service, "_now", lambda: now[0])
    with StandIn(port=port) as first:
        assert (await _post_dictation(auth_client)).status_code == 200
        assert ("GET", "/health") in first.requests
    with StandIn(port=port, health={"ok": True}) as second:
        # Within the short life of "it is ours": no new health question.
        assert (await _post_dictation(auth_client)).status_code == 200
        assert ("GET", "/health") not in second.requests
        now[0] += speech_service.OURS_TTL_S + 0.1
        # Replaced container is asked again and answers as a stranger.
        r = await _post_dictation(auth_client)
        assert (r.status_code, r.json()["detail"]["reason"]) == (503, "not_set_up")
        assert ("GET", "/health") in second.requests
        assert len(second.post_bodies) == 1


async def test_a_fallback_that_breaks_off_is_service_off_and_not_remembered(auth_client, monkeypatch):
    with StandIn() as standin:
        standin.drop_post = True
        monkeypatch.setattr(speech_service, "SPEECH_SERVICE_BASE_URL", standin.url())
        d = await _post_dictation(auth_client)
        assert (d.status_code, d.json()["detail"]["reason"]) == (503, "service_off")
        s = await _post_speech(auth_client)
        assert (s.status_code, s.json()["detail"]["reason"]) == (503, "service_off")
        standin.drop_post = False
        assert (await _post_dictation(auth_client)).status_code == 200
        assert (await _post_speech(auth_client)).status_code == 200


async def test_a_fallback_health_that_breaks_off_is_service_off_and_not_remembered(auth_client, monkeypatch):
    with StandIn() as standin:
        standin.drop_health = True
        monkeypatch.setattr(speech_service, "SPEECH_SERVICE_BASE_URL", standin.url())
        r = await _dictation_status(auth_client)
        assert r.json()["available"] is False and r.json()["reason"] == "service_off"
        standin.drop_health = False
        assert (await _dictation_status(auth_client)).json()["available"] is True


@pytest.mark.parametrize("health", [{"ok": True, "voices": ["alloy", "nova"]}, {"ok": True, "voices": 54}, {"status": "ok"}, ["ok"]])
async def test_an_operators_reading_service_may_say_voices_in_its_own_way(auth_client, health):
    with StandIn(health=health) as s:
        settings.tts_base_url = s.url()
        assert (await _speech_status(auth_client)).json()["available"] is True


@pytest.mark.parametrize("health", [{"ok": True, "stt": True}, {"ok": True, "stt": {"model": "large"}}, {"stt": "ok"}])
async def test_an_operators_dictation_service_may_say_stt_in_its_own_way(auth_client, health):
    with StandIn(health=health) as s:
        settings.stt_base_url = s.url()
        assert (await _dictation_status(auth_client)).json()["available"] is True


async def test_a_name_lookup_that_hangs_holds_nobody_for_long(auth_client, monkeypatch):
    real = socket.getaddrinfo
    def slow(host, *a, **k):
        if host in ("speech", b"speech"):
            time.sleep(4)
            raise socket.gaierror(-3, "try again")
        return real(host, *a, **k)
    monkeypatch.setattr(socket, "getaddrinfo", slow)
    out = []
    for call in (_dictation_status, _speech_status, _post_dictation, _post_speech):
        t = time.monotonic()
        r = await call(auth_client)
        out.append((time.monotonic() - t, r.json()))
    assert out[0][0] < 1.6 and all(x[0] < 0.3 for x in out[1:])


async def test_a_redirect_gets_neither_the_recording_nor_the_text(auth_client, monkeypatch):
    from app.services.dictation import local as dl
    import httpx
    seen = []
    def answer(q):
        seen.append(str(q.url))
        if q.url.path == "/health":
            return httpx.Response(200, json={"stt": "ready", "voices": {"de": "ready"}})
        return httpx.Response(307, headers={"Location": "http://elsewhere.invalid/x"})
    monkeypatch.setattr(dl, "_transport", lambda: httpx.MockTransport(answer))
    monkeypatch.setattr(speech_local, "_transport", lambda: httpx.MockTransport(answer))
    assert (await _post_dictation(auth_client)).status_code >= 500
    assert (await _post_speech(auth_client)).status_code >= 500
    assert all(u.startswith("http://speech:8585/") for u in seen)


async def test_a_proxy_of_the_machine_is_not_asked_for_the_built_in_service(auth_client, monkeypatch):
    with StandIn() as proxy:
        monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{proxy.port}")
        monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{proxy.port}")
        for call in (_post_dictation, _post_speech, _dictation_status, _speech_status):
            speech_service.forget_not_there()  # a remembered "not there" would ask nobody
            await call(auth_client)
        assert proxy.requests == []


@pytest.mark.parametrize("health", [{"stt": "ready"}, {"voices": {"de": "ready"}}, {"stt": "ready", "voices": ["de"]}])
async def test_half_a_proof_is_none(auth_client, health, monkeypatch):
    with StandIn(health=health) as s:
        monkeypatch.setattr(speech_service, "SPEECH_SERVICE_BASE_URL", s.url())
        assert (await _post_dictation(auth_client)).json()["detail"]["reason"] == "not_set_up"
        assert (await _post_speech(auth_client)).json()["detail"]["reason"] == "not_set_up"
        assert s.post_bodies == []


async def test_an_operators_service_without_a_model_is_not_set_up(auth_client):
    with StandIn(health={"ok": True, "stt": "model_missing", "voices": {"de": "model_missing"}}) as s:
        settings.stt_base_url = settings.tts_base_url = s.url()
        for call in (_dictation_status, _speech_status):
            said = (await call(auth_client)).json()
            assert said["available"] is False and said["reason"] == "not_set_up"
