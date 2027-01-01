#!/usr/bin/env python3
"""Local TTS server: the answers the operator hears never leave the machine.

A small OpenAI-shaped `POST /v1/audio/speech` around Piper (a local neural
voice, CPU only). MC's chat asks it through the backend; nothing else is
needed on the MC side but the address (`TTS_BASE_URL`).

Piper (the engine) is GPL-3.0, so it runs here as its own process and is
never imported by MC code. The voice file is NOT in the repository and is
NEVER downloaded while a request is served: `setup.sh` fetches it once, on
purpose, and the server refuses to start without it.

Runs on the HOST (launchd, see com.mc.tts.plist), bound to 127.0.0.1 only
(not exposed on LAN or Tailscale). The backend container reaches it as
`host.docker.internal`.

Setup + operation: see setup.sh / README.md in this directory.
"""
from __future__ import annotations

import io
import logging
import os
import threading
import time
import wave
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("mc.tts-server")

PORT = int(os.environ.get("TTS_PORT", "8587"))
# One voice file per language, chosen by the operator. Not part of the
# repository. The English file is optional: without it every answer keeps the
# German voice, exactly as before.
VOICE_PATH = Path(
    os.environ.get("TTS_VOICE_PATH", str(Path.home() / ".mc" / "voices" / "de_DE-thorsten-medium.onnx"))
)
VOICE_PATH_EN = Path(
    os.environ.get("TTS_VOICE_PATH_EN", str(Path.home() / ".mc" / "voices" / "en_US-ljspeech-medium.onnx"))
)
# Longest text accepted, in characters. The backend limits as well; this is
# the service's own bound so it holds for every caller.
MAX_CHARS = int(os.environ.get("TTS_MAX_CHARS", "6000"))

app = FastAPI(title="MC local TTS", docs_url=None, redoc_url=None)
_voices: dict[Path, object] = {}
# Piper's phonemizer is not safe to call from two threads at once.
_lock = threading.Lock()


class SpeechRequest(BaseModel):
    input: str
    # Accepted for the OpenAI shape and ignored: this server picks its voice
    # from the language, never from a voice name.
    model: str = ""
    voice: str = ""
    response_format: str = "wav"
    # Optional: the language of the answer; ``de`` or ``en``.
    language: str = ""


def _normalize_language(value: str | None) -> str:
    lang = (value or "").strip().lower()
    return "en" if lang.startswith("en") else "de"


def _voice_path(language: str | None) -> Path:
    # Both files or neither: the engine cannot load a voice without its config.
    config = VOICE_PATH_EN.with_name(VOICE_PATH_EN.name + ".json")
    if _normalize_language(language) == "en" and VOICE_PATH_EN.is_file() and config.is_file():
        return VOICE_PATH_EN
    return VOICE_PATH


def _load_voice(language: str = "de"):
    path = _voice_path(language)
    voice = _voices.get(path)
    if voice is None:
        from piper import PiperVoice

        if not path.is_file():
            raise FileNotFoundError(f"voice file missing: {path} (run setup.sh)")
        logger.info("loading voice %s …", path.name)
        t0 = time.monotonic()
        voice = PiperVoice.load(str(path))
        _voices[path] = voice
        logger.info("voice ready in %.1fs", time.monotonic() - t0)
    return voice


def synthesize(text: str, language: str = "de") -> bytes:
    """Text in, a mono 16-bit wav out, in the voice of ``language``."""
    voice = _load_voice(language)
    buf = io.BytesIO()
    with _lock, wave.open(buf, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(voice.config.sample_rate)
        for chunk in voice.synthesize(text):
            out.writeframes(chunk.audio_int16_bytes)
    return buf.getvalue()


@app.get("/health")
def health():
    return {"ok": True, "voice": VOICE_PATH.stem, "loaded": bool(_voices)}


@app.post("/v1/audio/speech")
def speech(req: SpeechRequest):
    """OpenAI shape: JSON in, audio bytes out. Errors are JSON with a status
    the caller can tell apart: 400 nothing to say, 413 too long, 415 format,
    500 the engine failed."""
    text = req.input.strip()
    if not text:
        return JSONResponse({"error": "empty"}, status_code=400)
    if len(text) > MAX_CHARS:
        return JSONResponse({"error": "too long"}, status_code=413)
    if req.response_format != "wav":
        return JSONResponse({"error": "only wav"}, status_code=415)
    language = _normalize_language(req.language)
    try:
        t0 = time.monotonic()
        audio = synthesize(text, language)
        logger.info("spoke %d chars (%s) -> %dKB in %.2fs", len(text), language, len(audio) // 1024, time.monotonic() - t0)
    except Exception as e:  # noqa: BLE001 — one bad text must not kill the server
        logger.exception("synthesis failed")
        return JSONResponse({"error": type(e).__name__}, status_code=500)
    return Response(content=audio, media_type="audio/wav")


if __name__ == "__main__":
    import uvicorn

    _load_voice()  # fail fast at startup, never on the first answer
    uvicorn.run(app, host="127.0.0.1", port=PORT)
