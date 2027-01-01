"""Reading an answer aloud: text in, audio out — local only, never a quiet detour.

``POST /api/v1/chat/speech`` takes the text of an answer and gives back audio.
Rules pinned here, each with a test that breaks when the rule is broken:

* it asks the local speech service and NO other address, whatever keys exist;
* a service that is off is "off": a clear refusal, no substitute voice;
* login and the length limits hold before the service is called;
* the text is cleaned in code first: the service never hears code or markup.
"""
from __future__ import annotations

import json
import socket
import threading

import httpx
import pytest
from httpx import AsyncClient

from app.config import settings
from app.services import speech
from app.services.speech import local as local_mod

URL = "/api/v1/chat/speech"
WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 40

GERMAN_EARLIER = "Der Test ist nicht grün und der Build läuft noch."  # lang-de-ok
ENGLISH_EARLIER = "The answer is not ready and the test is running."



@pytest.fixture(autouse=True)
def _settings():
    keep = (
        settings.tts_base_url, settings.openai_api_key, settings.speech_provider,
        settings.speech_max_chars, settings.speech_max_input_chars,
    )
    settings.tts_base_url = "http://tts.local.test:8587/v1"
    settings.speech_provider = "local"
    if hasattr(local_mod, "_NO_LANGUAGE"):
        local_mod._NO_LANGUAGE.clear()
    yield
    if hasattr(local_mod, "_NO_LANGUAGE"):
        local_mod._NO_LANGUAGE.clear()
    (
        settings.tts_base_url, settings.openai_api_key, settings.speech_provider,
        settings.speech_max_chars, settings.speech_max_input_chars,
    ) = keep


class _Service:
    def __init__(self, reply):
        self.reply = reply
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


@pytest.fixture
def service(monkeypatch):
    def _install(reply):
        svc = _Service(reply)
        monkeypatch.setattr(local_mod, "_transport", lambda: httpx.MockTransport(svc))
        return svc

    return _install


def _post(client: AsyncClient, text="Hallo zusammen.", **extra):  # lang-de-ok
    return client.post(URL, json={"text": text, **extra})


async def test_needs_a_login(client: AsyncClient):
    r = await _post(client)
    assert r.status_code in (401, 403)
    s = await client.get(URL + "/status")
    assert s.status_code in (401, 403)


async def test_audio_comes_back(auth_client, service):
    svc = service(httpx.Response(200, content=WAV, headers={"content-type": "audio/wav"}))
    r = await _post(auth_client)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("audio/wav")
    assert r.content == WAV
    assert r.headers.get("cache-control") == "no-store"
    assert [str(q.url) for q in svc.requests] == ["http://tts.local.test:8587/v1/audio/speech"]
    assert json.loads(svc.requests[0].content)["input"] == "Hallo zusammen."  # lang-de-ok


async def test_the_language_is_an_optional_field_and_the_old_fields_are_unchanged(auth_client, service):
    svc = service(httpx.Response(200, content=WAV))
    r = await _post(auth_client, "Der Test ist nicht grün.", language="en")  # lang-de-ok
    assert r.status_code == 200
    body = json.loads(svc.requests[0].content)
    assert body == {
        "input": "Der Test ist nicht grün.",  # lang-de-ok
        "response_format": "wav",
        "language": "de",  # lang-de-ok
    }


async def test_the_voice_language_is_sent_in_the_language_field(auth_client, service):
    svc = service(httpx.Response(200, content=WAV))
    r = await _post(auth_client, "The build passed with 214 tests.", language="de")  # lang-de-ok
    assert r.status_code == 200
    assert json.loads(svc.requests[0].content)["language"] == "en"


@pytest.mark.parametrize(
    "earlier, expected",
    [
        ([], "en"),
        (["Done."], "en"),
        (["the and or"], "en"),
        ([GERMAN_EARLIER], "de"),
    ],
)
async def test_undecided_answer_uses_the_first_decided_earlier_answer(auth_client, service, earlier, expected):
    svc = service(httpx.Response(200, content=WAV))
    r = await _post(auth_client, "Done.", language="en", earlier=earlier)
    assert r.status_code == 200
    assert json.loads(svc.requests[0].content)["language"] == expected


async def test_earlier_answers_decide_an_undecided_answer(auth_client, service):
    svc = service(httpx.Response(200, content=WAV))
    r = await _post(auth_client, "Done.", language="en", earlier=[GERMAN_EARLIER])  # lang-de-ok
    assert r.status_code == 200
    assert json.loads(svc.requests[0].content)["language"] == "de"  # lang-de-ok


async def test_earlier_answers_are_bounded_in_number_and_length(auth_client, service):
    service(httpx.Response(200, content=WAV))
    too_many = ["The test is not ready and the build is slow."] * 6
    r = await _post(auth_client, "Done.", language="en", earlier=too_many)
    assert r.status_code == 422
    too_long = ["The test is not ready and the build is slow." * 100]
    r = await _post(auth_client, "Done.", language="en", earlier=too_long)
    assert r.status_code == 422


VOICE_CASES = [
    # German answers, English interface, German earlier answer.
    ("Done.", ["Der Test ist nicht grün und der Build läuft noch."], "en", "de"),  # lang-de-ok
    ("Build läuft durch, 214 Tests bestanden.", ["Der Test ist nicht grün und der Build läuft noch."], "en", "de"),  # lang-de-ok
    ("Hier ist die Änderung:\n\n```ts\nconst items = ['the', 'and', 'or', 'but'];\nconst ready = items.length > 0;\n```\n\nSie ist nicht kaputt.", ["Der Test ist nicht grün und der Build läuft noch."], "en", "de"),  # lang-de-ok
    ("Der Test ist nicht grün.", ["Der Test ist nicht grün und der Build läuft noch."], "en", "de"),  # lang-de-ok
    ("Kannst du das bitte noch prüfen?", ["Der Test ist nicht grün und der Build läuft noch."], "en", "de"),  # lang-de-ok
    ("Wir haben heute keine Zeit für das.", ["Der Test ist nicht grün und der Build läuft noch."], "en", "de"),  # lang-de-ok
    ("Das ist ein sehr guter Vorschlag.", ["Der Test ist nicht grün und der Build läuft noch."], "en", "de"),  # lang-de-ok
    ("Bitte öffne die Datei und speichere sie.", ["Der Test ist nicht grün und der Build läuft noch."], "en", "de"),  # lang-de-ok
    ("Der Server ist schon wieder aus.", ["Der Test ist nicht grün und der Build läuft noch."], "en", "de"),  # lang-de-ok
    ("Wenn das so ist, dann warte ich.", ["Der Test ist nicht grün und der Build läuft noch."], "en", "de"),  # lang-de-ok
    ("Hier fehlt noch eine Zeile im Bericht.", ["Der Test ist nicht grün und der Build läuft noch."], "en", "de"),  # lang-de-ok
    ("Das Ergebnis überzeugt mich nicht.", ["Der Test ist nicht grün und der Build läuft noch."], "en", "de"),  # lang-de-ok
    ("Morgen wird der Bericht fertig.", ["Der Test ist nicht grün und der Build läuft noch."], "en", "de"),  # lang-de-ok
    ("Soll ich das jetzt starten?", ["Der Test ist nicht grün und der Build läuft noch."], "en", "de"),  # lang-de-ok
    ("Nein, so geht das nicht.", ["Der Test ist nicht grün und der Build läuft noch."], "en", "de"),  # lang-de-ok
    # English answers, German interface, English earlier answer.
    ("Done.", ["The answer is not ready and the test is running."], "de", "en"),  # lang-de-ok
    ("The build passed with 214 tests.", ["The answer is not ready and the test is running."], "de", "en"),  # lang-de-ok
    ("She said „Das ist nicht richtig“ and we agreed.", ["The answer is not ready and the test is running."], "de", "en"),  # lang-de-ok
    ("The file is not there.", ["The answer is not ready and the test is running."], "de", "en"),  # lang-de-ok
    ("Please run the tests again.", ["The answer is not ready and the test is running."], "de", "en"),  # lang-de-ok
    ("Can you check this now?", ["The answer is not ready and the test is running."], "de", "en"),  # lang-de-ok
    ("This is not the right branch.", ["The answer is not ready and the test is running."], "de", "en"),  # lang-de-ok
    ("There is no error in the log.", ["The answer is not ready and the test is running."], "de", "en"),  # lang-de-ok
    ("We have all the files.", ["The answer is not ready and the test is running."], "de", "en"),  # lang-de-ok
    ("That should work today.", ["The answer is not ready and the test is running."], "de", "en"),  # lang-de-ok
    ("I need a new plan.", ["The answer is not ready and the test is running."], "de", "en"),  # lang-de-ok
    ("How does this work?", ["The answer is not ready and the test is running."], "de", "en"),  # lang-de-ok
    ("The server is very slow.", ["The answer is not ready and the test is running."], "de", "en"),  # lang-de-ok
    ("Thank you, that is all.", ["The answer is not ready and the test is running."], "de", "en"),  # lang-de-ok
    ("Where are the files now?", ["The answer is not ready and the test is running."], "de", "en"),  # lang-de-ok
]


@pytest.mark.parametrize("text, earlier, interface, expected", VOICE_CASES)
async def test_voice_language_follows_the_answer_not_the_interface(auth_client, service, text, earlier, interface, expected):
    svc = service(httpx.Response(200, content=WAV))
    r = await _post(auth_client, text, language=interface, earlier=earlier)
    assert r.status_code == 200
    assert json.loads(svc.requests[0].content)["language"] == expected


async def test_the_service_hears_cleaned_text_never_code_or_markup(auth_client, service):
    svc = service(httpx.Response(200, content=WAV))
    md = "## Done\n\nSee [the docs](https://example.com/x).\n\n```sh\nrm -rf /\n```\n\n| a | b |\n|---|---|\n| 1 | 2 |\n"
    r = await _post(auth_client, md, language="en")
    assert r.status_code == 200
    heard = json.loads(svc.requests[0].content)["input"]
    for bad in ("rm -rf", "```", "http", "|", "##", "]("):
        assert bad not in heard
    assert "the docs" in heard and "code block" in heard and "table" in heard


async def test_cleaning_runs_off_the_event_loop(auth_client, service, monkeypatch):
    service(httpx.Response(200, content=WAV))
    from app.routers import chat_speech

    real = chat_speech.clean_for_speech
    seen: dict[str, int] = {}

    def spy(text, language=None):
        seen["thread"] = threading.get_ident()
        return real(text, language)

    monkeypatch.setattr(chat_speech, "clean_for_speech", spy)
    main = threading.get_ident()
    r = await _post(auth_client, "Hallo zusammen.")  # lang-de-ok
    assert r.status_code == 200
    assert seen["thread"] != main


async def test_service_off_says_so_and_nothing_else_is_tried(auth_client, service):
    service(httpx.ConnectError("refused"))
    r = await _post(auth_client)
    assert r.status_code == 503
    assert r.json()["detail"]["reason"] == "service_off"


@pytest.mark.parametrize("error", [httpx.ReadError, httpx.WriteError, httpx.DecodingError])
async def test_a_service_that_goes_away_in_the_middle_is_off_too(auth_client, service, error):
    service(error("gone"))
    r = await _post(auth_client)
    assert (r.status_code, r.json()["detail"]["reason"]) == (503, "service_off")


async def test_a_slow_service_is_called_slow(auth_client, service):
    service(httpx.ReadTimeout("slow"))
    r = await _post(auth_client)
    assert (r.status_code, r.json()["detail"]["reason"]) == (503, "service_slow")


async def test_no_address_set_uses_the_speech_container(auth_client, monkeypatch):
    from app.services import speech_service

    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/health"):
            return httpx.Response(200, json={"ok": True, "stt": "ready", "voices": {"de": "ready", "en": "ready"}})
        return httpx.Response(200, content=WAV)

    monkeypatch.setattr(local_mod, "_transport", lambda: httpx.MockTransport(answer))
    settings.tts_base_url = ""
    r = await _post(auth_client)
    assert r.status_code == 200 and r.content == WAV
    posts = [q for q in seen if q.method == "POST"]
    assert str(posts[0].url) == f"{speech_service.SPEECH_SERVICE_BASE_URL}/audio/speech"


@pytest.mark.parametrize("answer", [b"", b"not audio at all"])
async def test_an_answer_that_is_not_audio_is_a_failure(auth_client, service, answer):
    service(httpx.Response(200, content=answer))
    r = await _post(auth_client)
    assert (r.status_code, r.json()["detail"]["reason"]) == (502, "speech_failed")


async def test_service_error_is_a_failure_not_an_outage(auth_client, service):
    service(httpx.Response(500, json={"error": "RuntimeError"}))
    r = await _post(auth_client)
    assert (r.status_code, r.json()["detail"]["reason"]) == (502, "speech_failed")


async def test_too_long_by_the_service(auth_client, service):
    service(httpx.Response(413, json={"error": "too long"}))
    r = await _post(auth_client)
    assert (r.status_code, r.json()["detail"]["reason"]) == (413, "too_long")


async def test_length_limit_holds_before_the_service_is_asked(auth_client, service):
    svc = service(httpx.Response(200, content=WAV))
    settings.speech_max_chars = 50
    r = await _post(auth_client, "word " * 20)
    assert (r.status_code, r.json()["detail"]["reason"]) == (413, "too_long")
    assert svc.requests == []
    ok = await _post(auth_client, "word " * 9)
    assert ok.status_code == 200


async def test_the_limit_counts_what_is_said_not_the_markup(auth_client, service):
    svc = service(httpx.Response(200, content=WAV))
    settings.speech_max_chars = 80
    code = "```\n" + "x = 1\n" * 100 + "```"
    r = await _post(auth_client, "Short.\n\n" + code)
    assert r.status_code == 200
    assert len(svc.requests) == 1


async def test_the_raw_input_has_a_bound_too(auth_client, service):
    svc = service(httpx.Response(200, content=WAV))
    settings.speech_max_input_chars = 100
    r = await _post(auth_client, "a" * 101)
    assert (r.status_code, r.json()["detail"]["reason"]) == (413, "too_long")
    assert svc.requests == []


async def test_nothing_to_say_is_refused_not_sent(auth_client, service):
    svc = service(httpx.Response(200, content=WAV))
    r = await _post(auth_client, "✅ \U0001F680")
    assert (r.status_code, r.json()["detail"]["reason"]) == (422, "nothing_to_say")
    assert svc.requests == []


async def test_an_empty_text_is_refused(auth_client, service):
    r = await _post(auth_client, "   ")
    assert r.status_code == 422


async def test_a_bad_language_is_refused(auth_client, service):
    r = await _post(auth_client, "Hi", language="../etc")
    assert r.status_code == 422


async def test_a_provider_that_is_not_registered_is_refused_not_replaced(auth_client, service):
    svc = service(httpx.Response(200, content=WAV))
    settings.speech_provider = "cloud-voice"
    r = await _post(auth_client)
    assert (r.status_code, r.json()["detail"]["reason"]) == (503, "provider_unknown")
    assert svc.requests == []


async def test_nothing_is_stored(auth_client, service, tmp_path, monkeypatch):
    service(httpx.Response(200, content=WAV))
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    r = await _post(auth_client)
    assert r.status_code == 200
    assert list(tmp_path.iterdir()) == []


async def test_status_is_available_when_the_service_answers(auth_client, service):
    service(httpx.Response(200, json={"ok": True}))
    r = await auth_client.get(URL + "/status")
    assert r.status_code == 200
    body = r.json()
    assert body["available"] is True and body["provider"] == "local"
    assert body["max_chars"] == settings.speech_max_chars


async def test_status_is_unavailable_when_the_service_is_off(auth_client, service):
    service(httpx.ConnectError("refused"))
    r = await auth_client.get(URL + "/status")
    assert r.status_code == 200 and r.json()["available"] is False


# ── THE rule: no other address, whatever else is configured ───────────────


async def test_service_off_contacts_no_other_address(auth_client, monkeypatch):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()  # nothing listens here now
    settings.tts_base_url = f"http://127.0.0.1:{port}/v1"
    settings.openai_api_key = "sk-test-not-real"

    seen: list[str] = []
    real_send = httpx.AsyncClient.send

    async def spy(self, request, **kw):
        if request.url.host != "test":  # the test client's own call
            seen.append(str(request.url))
        return await real_send(self, request, **kw)

    monkeypatch.setattr(httpx.AsyncClient, "send", spy)
    r = await _post(auth_client)
    assert r.status_code == 503
    assert r.json()["detail"]["reason"] == "service_off"
    assert seen, "the spy saw nothing: the test proves nothing"
    assert all(u.startswith(f"http://127.0.0.1:{port}/") for u in seen), seen




async def test_detecting_the_language_runs_off_the_event_loop(auth_client, service, monkeypatch):
    service(httpx.Response(200, content=WAV))
    from app.routers import chat_speech

    real = chat_speech.resolve_language
    seen: dict[str, int] = {}

    def spy(*args):
        seen["thread"] = threading.get_ident()
        return real(*args)

    monkeypatch.setattr(chat_speech, "resolve_language", spy)
    r = await _post(auth_client, "Hallo zusammen.")  # lang-de-ok
    assert r.status_code == 200
    assert seen["thread"] != threading.get_ident()


async def test_the_words_for_code_are_in_the_language_of_the_answer_not_of_the_page(auth_client, service):
    svc = service(httpx.Response(200, content=WAV))
    md = "The build is ready and the test is running.\n\n```sh\nmake\n```\n"
    r = await _post(auth_client, md, language="de")  # lang-de-ok
    assert r.status_code == 200
    heard = json.loads(svc.requests[0].content)["input"]
    assert "Here is a code block" in heard


@pytest.mark.parametrize("status, answer", [(500, 502), (413, 413)])
async def test_only_a_refused_field_is_asked_a_second_time(auth_client, service, status, answer):
    svc = service(httpx.Response(status, json={"error": "no"}))
    r = await _post(auth_client, "The build is ready.", language="en")
    assert r.status_code == answer
    assert len(svc.requests) == 1


class _ByLanguageServer:
    """A strict server: it refuses a body that carries the unknown language field."""

    def __init__(self, status: int):
        self.status = status
        self.bodies: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.bodies.append(body)
        if "language" in body:
            return httpx.Response(self.status, json={"error": "unknown field language"})
        return httpx.Response(200, content=WAV)


@pytest.mark.parametrize("status", [400, 422])
async def test_a_strict_server_is_asked_once_without_language_and_then_remembered(auth_client, monkeypatch, status):
    strict = _ByLanguageServer(status)
    monkeypatch.setattr(local_mod, "_transport", lambda: httpx.MockTransport(strict))
    r = await _post(auth_client, "The build passed with 214 tests.", language="de")  # lang-de-ok
    assert r.status_code == 200 and r.content == WAV
    assert [("language" in body) for body in strict.bodies] == [True, False]
    assert strict.bodies[0]["language"] == "en"
    r2 = await _post(auth_client, "Where are the files now?", language="de")  # lang-de-ok
    assert r2.status_code == 200
    assert len(strict.bodies) == 3
    assert "language" not in strict.bodies[2]


async def test_a_tolerant_server_keeps_receiving_language(auth_client, monkeypatch):
    bodies: list[dict] = []

    def tolerant(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, content=WAV)

    monkeypatch.setattr(local_mod, "_transport", lambda: httpx.MockTransport(tolerant))
    for text in ("The build passed with 214 tests.", "Where are the files now?"):
        r = await _post(auth_client, text, language="de")  # lang-de-ok
        assert r.status_code == 200
    assert len(bodies) == 2
    assert [body["language"] for body in bodies] == ["en", "en"]


async def test_a_refused_text_fails_after_one_extra_request_and_does_not_mark_the_server(auth_client, monkeypatch):
    bodies: list[dict] = []
    refused = "This text is not accepted."

    def picky(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if body["input"] == refused:
            return httpx.Response(400, json={"error": "bad text"})
        return httpx.Response(200, content=WAV)

    monkeypatch.setattr(local_mod, "_transport", lambda: httpx.MockTransport(picky))
    r = await _post(auth_client, refused, language="de")  # lang-de-ok
    assert (r.status_code, r.json()["detail"]["reason"]) == (502, "speech_failed")
    assert len(bodies) == 2
    assert "language" in bodies[0] and "language" not in bodies[1]
    r2 = await _post(auth_client, "The build passed with 214 tests.", language="de")  # lang-de-ok
    assert r2.status_code == 200
    assert len(bodies) == 3
    assert bodies[2]["language"] == "en"


async def test_a_marked_address_does_not_hide_the_field_from_another_address(auth_client, monkeypatch):
    seen: dict[str, list[dict]] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.setdefault(request.url.host, []).append(body)
        if request.url.host == "strict.local.test" and "language" in body:
            return httpx.Response(400, json={"error": "unknown field language"})
        return httpx.Response(200, content=WAV)

    monkeypatch.setattr(local_mod, "_transport", lambda: httpx.MockTransport(handler))
    settings.tts_base_url = "http://strict.local.test/v1"
    r1 = await _post(auth_client, "The build passed with 214 tests.", language="de")  # lang-de-ok
    assert r1.status_code == 200
    assert len(seen["strict.local.test"]) == 2
    settings.tts_base_url = "http://tolerant.local.test/v1"
    r2 = await _post(auth_client, "The build passed with 214 tests.", language="de")  # lang-de-ok
    assert r2.status_code == 200
    assert len(seen["tolerant.local.test"]) == 1
    assert seen["tolerant.local.test"][0]["language"] == "en"
    settings.tts_base_url = "http://strict.local.test/v1"
    r3 = await _post(auth_client, "Where are the files now?", language="de")  # lang-de-ok
    assert r3.status_code == 200
    assert len(seen["strict.local.test"]) == 3
    assert "language" not in seen["strict.local.test"][2]

def test_the_registry_knows_only_what_is_registered():
    assert speech.registered() == ["local"]
