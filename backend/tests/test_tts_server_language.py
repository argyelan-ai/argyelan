"""The local speech server chooses its voice by the language of the answer."""
from __future__ import annotations

import importlib.util
import io
import sys
import types
import wave
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 40


def _server():
    path = ROOT / "scripts" / "tts-server" / "server.py"
    spec = importlib.util.spec_from_file_location("mc_tts_server_test", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _voices(monkeypatch, tmp_path, server):
    de = tmp_path / "de_DE-thorsten-medium.onnx"
    en = tmp_path / "en_US-ljspeech-medium.onnx"
    de.write_bytes(b"x")
    en.write_bytes(b"x")
    for voice in (de, en):
        voice.with_name(voice.name + ".json").write_bytes(b"{}")
    monkeypatch.setattr(server, "VOICE_PATH", de)
    monkeypatch.setattr(server, "VOICE_PATH_EN", en)
    return de, en


def test_the_language_field_picks_the_english_voice(monkeypatch, tmp_path):
    server = _server()
    _voices(monkeypatch, tmp_path, server)
    seen: list[tuple[str, str]] = []
    monkeypatch.setattr(server, "synthesize", lambda text, language="de": seen.append((text, language)) or WAV)
    client = TestClient(server.app)
    r = client.post("/v1/audio/speech", json={"input": "Hello", "language": "en"})
    assert r.status_code == 200
    assert seen == [("Hello", "en")]


def test_unknown_extra_fields_do_not_break_the_request(monkeypatch, tmp_path):
    server = _server()
    _voices(monkeypatch, tmp_path, server)
    seen: list[tuple[str, str]] = []
    monkeypatch.setattr(server, "synthesize", lambda text, language="de": seen.append((text, language)) or WAV)
    client = TestClient(server.app)
    r = client.post("/v1/audio/speech", json={"input": "Hello", "speed": 1.0, "unknown": "x"})
    assert r.status_code == 200
    assert seen == [("Hello", "de")]


def test_a_request_without_a_language_stays_german(monkeypatch, tmp_path):
    server = _server()
    _voices(monkeypatch, tmp_path, server)
    seen: list[tuple[str, str]] = []
    monkeypatch.setattr(server, "synthesize", lambda text, language="de": seen.append((text, language)) or WAV)
    client = TestClient(server.app)
    r = client.post("/v1/audio/speech", json={"input": "Hallo"})
    assert r.status_code == 200
    assert seen == [("Hallo", "de")]


def test_a_missing_english_voice_falls_back_to_german(monkeypatch, tmp_path):
    server = _server()
    de, _ = _voices(monkeypatch, tmp_path, server)
    missing = tmp_path / "missing.onnx"
    monkeypatch.setattr(server, "VOICE_PATH_EN", missing)
    assert server._voice_path("en") == de
    assert server._voice_path("de") == de
    assert server._voice_path("fr") == de


def test_with_both_voices_english_is_chosen(monkeypatch, tmp_path):
    server = _server()
    de, en = _voices(monkeypatch, tmp_path, server)
    assert server._voice_path("de") == de
    assert server._voice_path("en") == en
    assert server._voice_path("en-US") == en

def test_the_default_english_voice_is_ljspeech():
    server = _server()
    assert server.VOICE_PATH_EN.name == "en_US-ljspeech-medium.onnx"


class _Piper:
    """Stands in for the engine: the audio it makes names the file it was loaded from."""

    def __init__(self, path: str):
        self.name = Path(path).name
        self.config = types.SimpleNamespace(sample_rate=22_050)

    def synthesize(self, text):
        yield types.SimpleNamespace(audio_int16_bytes=self.name.encode().ljust(64, b" "))

    @classmethod
    def load(cls, path: str):
        if not Path(path + ".json").is_file():
            raise FileNotFoundError(path + ".json")
        return cls(path)


def _spoken_by(client, language: str) -> str:
    r = client.post("/v1/audio/speech", json={"input": "x", "language": language})
    assert r.status_code == 200, r.text
    with wave.open(io.BytesIO(r.content)) as audio:
        return audio.readframes(audio.getnframes()).decode().strip()


def test_each_language_is_spoken_by_its_own_voice_file(monkeypatch, tmp_path):
    server = _server()
    de, en = _voices(monkeypatch, tmp_path, server)
    monkeypatch.setitem(sys.modules, "piper", types.SimpleNamespace(PiperVoice=_Piper))
    client = TestClient(server.app)
    # Back and forth: a loaded voice must not answer for the other language.
    heard = [_spoken_by(client, language) for language in ("de", "en", "de", "en")]
    assert heard == [de.name, en.name, de.name, en.name]


def test_an_english_voice_without_its_config_is_spoken_in_german(monkeypatch, tmp_path):
    # setup.sh fetches the .onnx first and the .onnx.json after it.
    server = _server()
    de, en = _voices(monkeypatch, tmp_path, server)
    en.with_name(en.name + ".json").unlink()
    monkeypatch.setitem(sys.modules, "piper", types.SimpleNamespace(PiperVoice=_Piper))
    assert _spoken_by(TestClient(server.app), "en") == de.name
