"""The speech service: dictation and reading aloud on the operator's own machine.

Same OpenAI-shaped interface as ``scripts/stt-server`` and
``scripts/tts-server`` (``/v1/audio/transcriptions``, ``/v1/audio/speech``), so
the providers in the backend talk to it unchanged. faster-whisper writes down,
Piper (GPL-3.0, which is why it lives in this separate image) speaks.

The models are not part of the image. They are read from SPEECH_MODEL_DIR,
mounted read-only and filled by a loader:

    stt/     the Whisper model that writes down
    detect/  Whisper tiny, which only tells the language (optional)
    voices/  de.onnx + de.onnx.json, en.onnx + en.onnx.json

A loader writes a file under another name and renames it when it is whole. A
part without its files answers "model_missing"; files that appear or change
later are picked up without a restart. Nothing is fetched from the network,
nothing of a recording or a text is written to disk or to the log.
"""
from __future__ import annotations

import asyncio
import ctypes
import gc
import io
import logging
import os
import threading
import time
import traceback
import wave
from pathlib import Path

import numpy as np
from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel
from starlette.formparsers import MultiPartParser

# onnxruntime reports usage to its maker unless told not to, before it is
# imported. The image sets this as well.
os.environ["ORT_DISABLE_TELEMETRY"] = "1"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("mc.speech")
logging.getLogger("faster_whisper").setLevel(logging.WARNING)

MODEL_DIR = Path(os.environ.get("SPEECH_MODEL_DIR", "/models"))
PORT = int(os.environ.get("SPEECH_PORT", "8585"))
MAX_SECONDS = int(os.environ.get("SPEECH_MAX_SECONDS", "600"))
MAX_BYTES = int(os.environ.get("SPEECH_MAX_BYTES", str(25 * 1024 * 1024)))
MAX_CHARS = int(os.environ.get("SPEECH_MAX_CHARS", "6000"))
#: Threads of the models, not a CPU limit of the container: Docker refuses to
#: start one that asks for more CPUs than the machine has.
THREADS = int(os.environ.get("SPEECH_THREADS") or 0) or min(
    4, len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1
)
VOICE_LANGUAGES = ("de", "en")
#: Another language than the first needs this many times its probability: with
#: a strong accent the model wavers, and the first is what is mostly spoken.
FIRST_LANGUAGE_BONUS = 4.0


def _short(language: str) -> str:
    return language.strip().lower().split("-")[0]


def _candidates(configured: str) -> list[str]:
    """The languages a dictation is compared against, the usual one first.
    Never only one: a wrongly forced language makes the small model translate."""
    languages = list(dict.fromkeys(_short(x) for x in configured.split(",") if x.strip()))
    if not languages:
        return ["de", "en"]
    if len(languages) == 1:
        languages.append("en" if languages[0] != "en" else "de")
    return languages


LANGUAGES = _candidates(os.environ.get("SPEECH_LANGUAGES", ""))


def nobody_speaks(samples) -> bool:
    """Silence or steady noise (16 kHz floats in -1..1). Whisper answers such
    a recording with an invented phrase ("Thank you."), so it is not asked.
    Speech is loud and quiet in turns; a fan or a silent room is not."""
    import numpy as np

    frame = 480  # 30 ms
    n = len(samples) // frame
    if n < 4:
        return True
    power = np.mean(np.square(np.asarray(samples[: n * frame], dtype="float64").reshape(n, frame)), axis=1)
    level = 10 * np.log10(power + 1e-12)
    # The loudest 0.3 s, not a share of the recording: one short sentence in a
    # minute of quiet is still speech. Fewer frames than that are a click.
    loud, quiet = np.sort(level)[-min(10, max(1, n // 20))], np.percentile(level, 10)
    return bool(loud < -60 or loud - quiet < 5)


def choose_language(probabilities: dict[str, float], languages: list[str]) -> str | None:
    """The language of a recording among those spoken here; the first one
    unless another is clearly ahead. ``None``: let the model guess."""
    known = [x for x in languages if x in probabilities]
    if not known:
        return None
    best = max(known, key=probabilities.__getitem__)
    return best if probabilities[best] > FIRST_LANGUAGE_BONUS * probabilities[known[0]] else known[0]


# ── the models ──────────────────────────────────────────────────────────
class ModelMissing(Exception):
    pass


class Part:
    """One model: present when its files are, loaded on first use, loaded
    again when the files change."""

    def __init__(self, name: str, files, load):
        self.name, self.files, self.load = name, files, load
        self._lock = threading.Lock()
        self._model = self._loaded = self._damaged = None

    def _signature(self):
        try:
            return tuple((str(p), p.stat().st_size, p.stat().st_mtime_ns) for p in self.files()) or None
        except OSError:
            return None

    def state(self) -> str:
        signature = self._signature()
        return "ready" if signature and signature != self._damaged else "model_missing"

    def get(self):
        with self._lock:
            signature = self._signature()
            if not signature or signature == self._damaged:
                raise ModelMissing(self.name)
            if signature != self._loaded:
                self._model = self._loaded = None
                started = time.monotonic()
                try:
                    self._model = self.load()
                except Exception as e:  # noqa: BLE001 — a damaged file must not kill the service
                    logger.error("%s does not load: %s", self.name, type(e).__name__)
                    self._damaged = signature
                    raise ModelMissing(self.name) from e
                self._loaded = signature
                logger.info("%s loaded in %.1fs", self.name, time.monotonic() - started)
            return self._model


def _whisper_files(directory: str):
    def files() -> list[Path]:
        root = MODEL_DIR / directory
        vocabulary = sorted(p for p in root.glob("vocabulary.*") if p.suffix != ".part")
        # Without tokenizer.json the library would fetch one from the network.
        wanted = [root / "model.bin", root / "config.json", root / "tokenizer.json", *vocabulary[:1]]
        return wanted if vocabulary and all(p.is_file() for p in wanted) else []

    return files


def _load_whisper(directory: str):
    def load():
        from faster_whisper import WhisperModel

        return WhisperModel(str(MODEL_DIR / directory), device="cpu", compute_type="int8",
                            cpu_threads=THREADS, local_files_only=True)

    return load


class Voice:
    def __init__(self, model: Path):
        import json

        import onnxruntime
        from piper_tts.config import PiperConfig
        from piper_tts.voice import PiperVoice

        # PiperVoice.load takes every core; the thread count is set here.
        options = onnxruntime.SessionOptions()
        options.intra_op_num_threads = THREADS
        self._voice = PiperVoice(
            config=PiperConfig.from_dict(json.loads(Path(f"{model}.json").read_text(encoding="utf-8"))),
            session=onnxruntime.InferenceSession(str(model), sess_options=options,
                                                 providers=["CPUExecutionProvider"]),
        )
        self.sample_rate = self._voice.config.sample_rate

    def pcm(self, text: str):
        for chunk in self._voice.synthesize(text):
            yield chunk.audio_int16_bytes


def _voice_part(language: str) -> Part:
    def model() -> Path:
        return MODEL_DIR / "voices" / f"{language}.onnx"

    def files() -> list[Path]:
        wanted = [model(), Path(f"{model()}.json")]
        return wanted if all(p.is_file() for p in wanted) else []

    return Part(f"voice_{language}", files, lambda: Voice(model()))


PARTS = {
    "stt": Part("stt", _whisper_files("stt"), _load_whisper("stt")),
    "detect": Part("detect", _whisper_files("detect"), _load_whisper("detect")),
    **{f"voice_{x}": _voice_part(x) for x in VOICE_LANGUAGES},
}


# ── writing down ────────────────────────────────────────────────────────
class Unreadable(Exception):
    pass


class TooLong(Exception):
    pass


def _container_of(data: bytes) -> str | None:
    """The one reader the decoder may use, from the first bytes. Left to guess,
    it would also open playlists and session descriptions behind a tag, which
    reach for other files and addresses."""
    head = data[:12]
    for magic, name in ((b"RIFF", "wav"), (b"OggS", "ogg"), (b"fLaC", "flac"), (b"ID3", "mp3"),
                        (b"caff", "caf"), (b"\x1a\x45\xdf\xa3", "matroska")):
        if head.startswith(magic):
            return name
    if head[4:8] == b"ftyp":
        return "mov"  # mp4, m4a
    if len(head) > 1 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0:
        return "aac" if head[1] & 0xF6 == 0xF0 else "mp3"
    return None


def decode(data: bytes) -> np.ndarray:
    """16 kHz mono floats. Stops as soon as the recording is too long, so a
    small file that unpacks to hours never fills the memory."""
    import av

    reader = _container_of(data)
    if reader is None:
        raise Unreadable
    limit, total, pieces = MAX_SECONDS * 16000, 0, []
    try:
        with av.open(io.BytesIO(data), format=reader, metadata_errors="ignore") as container:
            resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)

            def frames():
                yield from container.decode(container.streams.audio[0])
                yield None  # what the resampler still holds

            for frame in frames():
                for out in resampler.resample(frame):
                    pieces.append(out.to_ndarray().reshape(-1))
                    total += pieces[-1].size
                if total > limit:
                    raise TooLong
    except TooLong:
        raise
    except Exception as e:  # noqa: BLE001 — whatever the decoder says: this file is the problem
        raise Unreadable from e
    if not pieces:
        raise Unreadable
    return np.concatenate(pieces).astype(np.float32) / 32768.0


#: One dictation at a time: two at once are slower each and need twice the memory.
_writing = threading.Lock()
#: Writing down longer audio than this leaves much memory behind.
LONG_SECONDS = 120


class Abandoned(Exception):
    """The caller hung up; nobody would read the result."""


def _still_wanted(gone: threading.Event) -> None:
    if gone.is_set():
        raise Abandoned


def _heard(model, samples) -> str | None:
    # Without the silence around the words: silence alone sounds like any language.
    _, _, probabilities = model.detect_language(samples, vad_filter=True)
    return choose_language(dict(probabilities), LANGUAGES)


def _language_of(model, samples) -> str | None:
    """The small model tells quickly. It mistakes some German for English, and
    English forced on German gets translated: anything but the usual language
    is confirmed by the model that writes."""
    try:
        detector = PARTS["detect"].get()
    except ModelMissing:
        return _heard(model, samples)  # slower, same answer
    language = _heard(detector, samples)
    return language if language == LANGUAGES[0] else _heard(model, samples)


def _give_memory_back(model) -> None:
    """After a long recording gigabytes stay with the process. Loading the
    weights again and trimming the heap returns them to the machine."""
    try:
        if hasattr(model, "model"):
            model.model.unload_model()
            model.model.load_model()
        gc.collect()
        ctypes.CDLL(None).malloc_trim(0)
    except (AttributeError, OSError, RuntimeError) as e:  # no glibc, or no such model
        logger.warning("memory not returned: %s", type(e).__name__)


def transcribe_recording(data: bytes, requested: str, gone: threading.Event) -> tuple[str, str | None]:
    with _writing:
        _still_wanted(gone)
        model = PARTS["stt"].get()
        samples = decode(data)
        if nobody_speaks(samples):
            return "", None
        language = requested if requested in model.supported_languages else None
        if language is None:
            language = _language_of(model, samples)
        _still_wanted(gone)
        try:
            # Each window on its own: carried-over text makes Whisper repeat
            # itself. Silence is cut out, or words are invented for it.
            segments, _ = model.transcribe(samples, language=language, beam_size=1,
                                           condition_on_previous_text=False, vad_filter=True)
            pieces = []
            for segment in segments:  # the next window is only computed when asked for
                pieces.append(segment.text)
                _still_wanted(gone)
            return "".join(pieces).strip(), language
        finally:
            if len(samples) > LONG_SECONDS * 16000:
                _give_memory_back(model)


# ── reading aloud ───────────────────────────────────────────────────────
#: Piper's phonemizer is not safe to call from two threads at once.
_speaking = threading.Lock()


def voice_for(language: str):
    """The voice of that language, else that of the usual language, else any."""
    for name in dict.fromkeys([language, *LANGUAGES, *VOICE_LANGUAGES]):
        part = PARTS.get(f"voice_{name}")
        if part is not None:
            try:
                return part.get()
            except ModelMissing:
                continue
    raise ModelMissing("voice")


def synthesize(text: str, language: str, gone: threading.Event) -> bytes:
    with _speaking:
        _still_wanted(gone)
        voice = voice_for(language)
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(voice.sample_rate)
            for chunk in voice.pcm(text):  # one sentence each
                out.writeframes(chunk)
                _still_wanted(gone)
        return buffer.getvalue()


# ── the interface ───────────────────────────────────────────────────────
def _error(reason: str, status: int) -> JSONResponse:
    return JSONResponse({"error": reason}, status_code=status)


class BodyLimit:
    """Refuses a body over MAX_BYTES before it is parsed, with or without a
    Content-Length."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST":
            return await self.app(scope, receive, send)
        messages, size = [], 0
        while True:
            message = await receive()
            messages.append(message)
            size += len(message.get("body", b""))
            if size > MAX_BYTES:
                return await _error("too long", 413)(scope, receive, send)
            if message["type"] != "http.request" or not message.get("more_body"):
                break

        async def replay():
            return messages.pop(0) if messages else await receive()

        await self.app(scope, replay, send)


# Uploads stay in memory: the parser would spool anything over 1 MB to disk.
MultiPartParser.spool_max_size = MAX_BYTES + 1

app = FastAPI(title="MC speech", docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(BodyLimit)


class SpeechRequest(BaseModel):
    input: str
    # Accepted for the OpenAI shape and ignored: the language chooses the voice.
    model: str = ""
    voice: str = ""
    language: str = ""
    response_format: str = "wav"


@app.get("/health")
async def health():
    """Always 200 while the process answers; each part says for itself."""
    return {
        "ok": True,
        "stt": PARTS["stt"].state(),
        "detect": PARTS["detect"].state(),
        "voices": {x: PARTS[f"voice_{x}"].state() for x in VOICE_LANGUAGES},
    }


def _failed(what: str, e: Exception) -> JSONResponse:
    # Type and code lines only: an error message may quote the text or the audio.
    logger.error("%s failed: %s\n%s", what, type(e).__name__, "".join(traceback.format_tb(e.__traceback__)))
    return _error(type(e).__name__, 500)


async def _while_wanted(request: Request, work, *args):
    """Run the work in a thread and tell it when the caller hangs up."""
    gone = threading.Event()

    async def watch():
        while not await request.is_disconnected():
            await asyncio.sleep(0.5)
        gone.set()

    watcher = asyncio.create_task(watch())
    try:
        return await run_in_threadpool(work, *args, gone)
    finally:
        watcher.cancel()


@app.post("/v1/audio/transcriptions")
async def transcriptions(
    request: Request, file: UploadFile = File(...), model: str = Form(""), language: str = Form("")
):
    """Multipart file in, ``{"text": …, "language": …}`` out. ``language`` in
    the request is the operator's own choice and the only way to force one."""
    data = await file.read()
    if not data:
        return _error("empty file", 400)
    started = time.monotonic()
    try:
        text, heard = await _while_wanted(request, transcribe_recording, data, _short(language))
    except Abandoned:
        logger.info("a dictation was given up after %.1fs", time.monotonic() - started)
        return _error("abandoned", 499)
    except ModelMissing:
        return _error("model_missing", 503)
    except Unreadable:
        return _error("unreadable", 400)
    except TooLong:
        return _error("too long", 413)
    except Exception as e:  # noqa: BLE001 — one bad clip must not kill the service
        return _failed("transcription", e)
    logger.info("transcribed %d KB in %.1fs", len(data) // 1024, time.monotonic() - started)
    return {"text": text, "language": heard}


@app.post("/v1/audio/speech")
async def speech(req: SpeechRequest, request: Request):
    """JSON in, wav out."""
    text = req.input.strip()
    if not text:
        return _error("empty", 400)
    if len(text) > MAX_CHARS:
        return _error("too long", 413)
    if req.response_format != "wav":
        return _error("only wav", 415)
    started = time.monotonic()
    try:
        audio = await _while_wanted(request, synthesize, text, _short(req.language))
    except Abandoned:
        return _error("abandoned", 499)
    except ModelMissing:
        return _error("model_missing", 503)
    except Exception as e:  # noqa: BLE001 — one bad text must not kill the service
        return _failed("synthesis", e)
    logger.info("spoke %d characters in %.1fs", len(text), time.monotonic() - started)
    return Response(content=audio, media_type="audio/wav")


if __name__ == "__main__":
    import uvicorn

    # The container has its own network; the compose file publishes no port.
    uvicorn.run(app, host="0.0.0.0", port=PORT, access_log=False)  # noqa: S104
