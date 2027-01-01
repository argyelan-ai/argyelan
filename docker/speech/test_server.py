"""Tests of the speech service with stand-in models: no weights, no network.

Run: pip install --require-hashes -r requirements.lock && pip install pytest
     && pytest -q docker/speech/test_server.py
The real models are exercised by smoke.py against the built image.
"""
from __future__ import annotations

import ast
import importlib.util
import io
import logging
import threading
import time
import wave
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

HERE = Path(__file__).parent
WHISPER_FILES = ("model.bin", "config.json", "tokenizer.json", "vocabulary.txt")


def load_server(monkeypatch, model_dir: Path, **env):
    monkeypatch.setenv("SPEECH_MODEL_DIR", str(model_dir))
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    spec = importlib.util.spec_from_file_location("speech_server", HERE / "server.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def put(model_dir: Path, *parts: str) -> None:
    """Write stand-in model files for the named parts."""
    for part in parts:
        if part in ("stt", "detect"):
            (model_dir / part).mkdir(parents=True, exist_ok=True)
            for name in WHISPER_FILES:
                (model_dir / part / name).write_bytes(b"x")
        else:
            (model_dir / "voices").mkdir(parents=True, exist_ok=True)
            (model_dir / "voices" / f"{part}.onnx").write_bytes(b"x")
            (model_dir / "voices" / f"{part}.onnx.json").write_bytes(b"{}")


def wav(seconds: float = 2.0, level: float = 0.3) -> bytes:
    """A tone that is loud and quiet in turns, like speech for the silence gate."""
    t = np.arange(int(seconds * 16000)) / 16000
    samples = level * np.sin(2 * np.pi * 300 * t) * (np.sin(2 * np.pi * 2 * t) > 0)
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(16000)
        out.writeframes((samples * 32767).astype("<i2").tobytes())
    return buffer.getvalue()


class FakeWhisper:
    supported_languages = ["de", "en", "hu", "fr"]

    def __init__(self, probabilities=None, delay=0.0):
        self.probabilities = probabilities or {"de": 0.9, "en": 0.1}
        self.delay = delay
        self.calls: list[str | None] = []
        self.detections = 0
        self.running = 0
        self.most_at_once = 0

    def detect_language(self, samples):
        self.detections += 1
        best = max(self.probabilities, key=self.probabilities.get)
        return best, self.probabilities[best], list(self.probabilities.items())

    def transcribe(self, samples, language=None, **options):
        self.running += 1
        self.most_at_once = max(self.most_at_once, self.running)
        time.sleep(self.delay)
        self.running -= 1
        self.calls.append(language)

        class Segment:
            text = " hello there"

        return iter([Segment()]), None


def fake_models(server, **by_part):
    """Replace the loaders; the file checks stay real."""
    loaded: list[str] = []
    for name, part in server.PARTS.items():
        def load(name=name):
            loaded.append(name)
            return by_part.get(name) or FakeWhisper()
        part.load = load
    return loaded


def post_audio(client, data: bytes, **form):
    return client.post("/v1/audio/transcriptions", files={"file": ("a.wav", data)}, data=form)


# ── starting without models ─────────────────────────────────────────────
def test_health_says_what_is_missing(monkeypatch, tmp_path):
    server = load_server(monkeypatch, tmp_path)
    r = TestClient(server.app).get("/health")
    assert r.status_code == 200
    assert r.json() == {
        "ok": True,
        "stt": "model_missing",
        "detect": "model_missing",
        "voices": {"de": "model_missing", "en": "model_missing"},
    }


def test_requests_without_a_model_say_so(monkeypatch, tmp_path):
    client = TestClient(load_server(monkeypatch, tmp_path).app)
    for r in (post_audio(client, wav()), client.post("/v1/audio/speech", json={"input": "Hi"})):
        assert r.status_code == 503
        assert r.json() == {"error": "model_missing"}


def test_models_that_appear_later_are_used_without_a_restart(monkeypatch, tmp_path):
    server = load_server(monkeypatch, tmp_path)
    loaded = fake_models(server)
    client = TestClient(server.app)
    assert post_audio(client, wav()).status_code == 503
    put(tmp_path, "stt", "en")
    health = client.get("/health").json()
    assert (health["stt"], health["voices"]["en"], health["voices"]["de"]) == ("ready", "ready", "model_missing")
    assert post_audio(client, wav()).json()["text"] == "hello there"
    assert post_audio(client, wav()).status_code == 200
    assert loaded.count("stt") == 1  # the second request reuses the model


def test_half_a_model_is_missing(monkeypatch, tmp_path):
    server = load_server(monkeypatch, tmp_path)
    put(tmp_path, "stt")
    (tmp_path / "stt" / "tokenizer.json").unlink()  # the library would fetch it from the network
    assert TestClient(server.app).get("/health").json()["stt"] == "model_missing"


def test_unfinished_files_and_the_loader_state_are_ignored(monkeypatch, tmp_path):
    server = load_server(monkeypatch, tmp_path)
    put(tmp_path, "stt")
    (tmp_path / "state.json").write_text("{}")
    (tmp_path / "stt" / "vocabulary.txt").rename(tmp_path / "stt" / "vocabulary.txt.part")
    assert TestClient(server.app).get("/health").json()["stt"] == "model_missing"


def test_a_model_that_does_not_load_counts_as_missing_until_it_changes(monkeypatch, tmp_path):
    server = load_server(monkeypatch, tmp_path)
    put(tmp_path, "stt")
    tries = []

    def load():
        tries.append(1)
        if (tmp_path / "stt" / "model.bin").read_bytes() == b"x":
            raise RuntimeError("damaged")
        return FakeWhisper()

    server.PARTS["stt"].load = load
    client = TestClient(server.app)
    assert post_audio(client, wav()).status_code == 503
    assert client.get("/health").json()["stt"] == "model_missing"
    assert post_audio(client, wav()).status_code == 503
    assert len(tries) == 1
    (tmp_path / "stt" / "model.bin").write_bytes(b"repaired")
    assert client.get("/health").json()["stt"] == "ready"
    assert post_audio(client, wav()).status_code == 200


# ── the dictation language ──────────────────────────────────────────────
@pytest.mark.parametrize(
    ("configured", "expected"),
    [(None, ["de", "en"]), ("", ["de", "en"]), ("de", ["de", "en"]),
     ("en", ["en", "de"]), ("hu", ["hu", "en"]), ("en-GB, de-CH", ["en", "de"])],
)
def test_at_least_two_languages_are_compared(monkeypatch, tmp_path, configured, expected):
    env = {} if configured is None else {"SPEECH_LANGUAGES": configured}
    assert load_server(monkeypatch, tmp_path, **env).LANGUAGES == expected


@pytest.mark.parametrize(
    ("probabilities", "heard"),
    [({"de": 0.3, "en": 0.6, "hu": 0.1}, "de"),   # not four times ahead
     ({"de": 0.1, "en": 0.8}, "en"),              # clearly ahead
     ({"de": 0.01, "en": 0.01, "hu": 0.9}, "de")],  # a foreign guess never wins
)
def test_the_first_language_wins_unless_another_is_clearly_ahead(monkeypatch, tmp_path, probabilities, heard):
    server = load_server(monkeypatch, tmp_path, SPEECH_LANGUAGES="de")
    put(tmp_path, "stt", "detect")
    model, detector = FakeWhisper(), FakeWhisper(probabilities)
    fake_models(server, stt=model, detect=detector)
    r = post_audio(TestClient(server.app), wav())
    assert model.calls == [heard]
    assert r.json()["language"] == heard
    assert (detector.detections, model.detections) == (1, 0)


def test_only_a_request_fixes_the_language(monkeypatch, tmp_path):
    server = load_server(monkeypatch, tmp_path)
    put(tmp_path, "stt", "detect")
    model, detector = FakeWhisper(), FakeWhisper()
    fake_models(server, stt=model, detect=detector)
    post_audio(TestClient(server.app), wav(), language="en-US")
    assert model.calls == ["en"] and detector.detections == 0


def test_without_the_small_model_the_large_one_detects(monkeypatch, tmp_path):
    server = load_server(monkeypatch, tmp_path)
    put(tmp_path, "stt")
    model = FakeWhisper({"de": 0.05, "en": 0.9})
    fake_models(server, stt=model)
    post_audio(TestClient(server.app), wav())
    assert model.calls == ["en"] and model.detections == 1


def test_shared_rules_match_the_service_for_the_mac():
    """The silence gate and the language choice are copies; they must not drift."""
    def functions(path: Path):
        tree = ast.parse(path.read_text())
        return {n.name: ast.dump(n) for n in tree.body if isinstance(n, ast.FunctionDef)}

    mac = functions(HERE.parents[1] / "scripts" / "stt-server" / "server.py")
    here = functions(HERE / "server.py")
    for name in ("nobody_speaks", "choose_language"):
        assert here[name] == mac[name], name


# ── what comes in ───────────────────────────────────────────────────────
@pytest.fixture()
def ready(monkeypatch, tmp_path):
    server = load_server(monkeypatch, tmp_path, SPEECH_MAX_SECONDS="3", SPEECH_MAX_BYTES="200000")
    put(tmp_path, "stt", "detect", "de", "en")
    model = FakeWhisper()
    fake_models(server, stt=model)
    return server, model, TestClient(server.app)


def test_silence_gives_no_text_and_is_not_asked(ready):
    _, model, client = ready
    r = post_audio(client, wav(level=0.0))
    assert r.json()["text"] == "" and model.calls == []


@pytest.mark.parametrize(
    "data",
    [b"not audio at all" * 20, b"RIFF\x00\x00\x00\x00WAVEbroken", b"\x1a\x45\xdf\xa3" + b"\x00" * 100,
     b"#EXTM3U\n#EXTINF:1,\n/etc/passwd\n", b"ffconcat version 1.0\nfile /etc/passwd\n"],
)
def test_a_broken_file_is_unreadable(ready, data):
    r = post_audio(ready[2], data)
    assert (r.status_code, r.json()) == (400, {"error": "unreadable"})


def test_limits_for_length_and_size(ready):
    _, _, client = ready
    assert post_audio(client, wav(2.9)).status_code == 200
    long = post_audio(client, wav(3.5))
    assert (long.status_code, long.json()) == (413, {"error": "too long"})
    big = post_audio(client, b"RIFF" + b"\x00" * 300000)
    assert (big.status_code, big.json()) == (413, {"error": "too long"})


def test_a_body_without_a_length_is_cut_off_too(ready):
    _, _, client = ready
    r = client.post(
        "/v1/audio/transcriptions",
        content=(b"\x00" * 50000 for _ in range(10)),
        headers={"content-type": "multipart/form-data; boundary=b"},
    )
    assert r.status_code == 413


def test_two_dictations_run_one_after_the_other(ready):
    _, model, client = ready
    model.delay = 0.2
    codes: list[int] = []
    threads = [threading.Thread(target=lambda: codes.append(post_audio(client, wav()).status_code)) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert codes == [200, 200, 200] and model.most_at_once == 1


def test_health_answers_during_a_dictation(ready):
    server, model, _ = ready
    model.delay = 1.0
    with TestClient(server.app) as client:
        busy = threading.Thread(target=lambda: post_audio(client, wav()))
        busy.start()
        time.sleep(0.3)
        started = time.monotonic()
        assert client.get("/health").status_code == 200
        assert time.monotonic() - started < 0.5
        busy.join()


def test_a_recording_stays_in_memory_and_out_of_the_log(monkeypatch, tmp_path, caplog):
    import tempfile

    def no_disk(*args, **kwargs):
        raise AssertionError("a recording was written to disk")

    monkeypatch.setattr(tempfile, "TemporaryFile", no_disk)
    monkeypatch.setattr(tempfile, "NamedTemporaryFile", no_disk)
    server = load_server(monkeypatch, tmp_path, SPEECH_MAX_BYTES="3000000")
    put(tmp_path, "stt", "detect")
    fake_models(server)
    client = TestClient(server.app)
    caplog.set_level(logging.DEBUG, logger="mc.speech")
    r = client.post("/v1/audio/transcriptions", files={"file": ("private-name.wav", wav(40))})
    assert r.status_code == 200 and len(wav(40)) > 1024 * 1024
    assert "private-name" not in caplog.text and "hello there" not in caplog.text


# ── reading aloud ───────────────────────────────────────────────────────
class FakeVoice:
    def __init__(self, name, spoken):
        self.name, self.spoken, self.sample_rate = name, spoken, 22050

    def pcm(self, text):
        self.spoken.append(self.name)
        yield b"\x00\x01" * 100


def voices(monkeypatch, tmp_path, *present, **env):
    server = load_server(monkeypatch, tmp_path, **env)
    put(tmp_path, *present)
    spoken: list[str] = []
    fake_models(server, **{f"voice_{n}": FakeVoice(n, spoken) for n in ("de", "en")})
    return TestClient(server.app), spoken


@pytest.mark.parametrize(
    ("body", "voice"),
    [({}, "de"), ({"language": "en"}, "en"), ({"language": "de"}, "de"), ({"language": "en-US"}, "en"),
     ({"language": "fr"}, "de"), ({"voice": "alloy", "model": "tts-1"}, "de")],
)
def test_the_language_field_chooses_the_voice(monkeypatch, tmp_path, body, voice):
    client, spoken = voices(monkeypatch, tmp_path, "de", "en")
    r = client.post("/v1/audio/speech", json={"input": "Test", "response_format": "wav", **body})
    assert r.status_code == 200 and r.content[:4] == b"RIFF" and r.content[8:12] == b"WAVE"
    assert spoken == [voice]


def test_a_missing_voice_is_replaced_by_the_other(monkeypatch, tmp_path):
    client, spoken = voices(monkeypatch, tmp_path, "de")
    assert client.post("/v1/audio/speech", json={"input": "Hi", "language": "en"}).status_code == 200
    assert spoken == ["de"]


def test_without_a_language_the_first_configured_one_speaks(monkeypatch, tmp_path):
    client, spoken = voices(monkeypatch, tmp_path, "de", "en", SPEECH_LANGUAGES="en,de")
    client.post("/v1/audio/speech", json={"input": "Hi"})
    assert spoken == ["en"]


def test_text_limits(monkeypatch, tmp_path):
    client, _ = voices(monkeypatch, tmp_path, "de", SPEECH_MAX_CHARS="10")
    for body, code in (({"input": "  "}, 400), ({"input": "x" * 11}, 413),
                       ({"input": "ok", "response_format": "mp3"}, 415)):
        assert client.post("/v1/audio/speech", json=body).status_code == code
