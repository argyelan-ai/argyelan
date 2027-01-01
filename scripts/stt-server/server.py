#!/usr/bin/env python3
"""Local STT server — the operator's voice never leaves the machine.

An OpenAI-compatible `/v1/audio/transcriptions` endpoint around a speech model
running on Apple Silicon via MLX. MC's transcription speaks exactly this
protocol, so pointing `STT_BASE_URL` here is the whole integration — no MC
code knows or cares which model answers.

Engines (`STT_ENGINE`), one loaded at a time:

* `whisper` (what setup.sh installs): Whisper large-v3-turbo. The language can be SET: the
  `language` field of a request, else the best of `STT_LANGUAGES`.
* `parakeet`: Parakeet TDT 0.6B v3. Faster, but it only guesses the language
  among 25 and cannot be told: with an accent, German came out in Cyrillic.

Before the transcription model is asked, Silero VAD (ONNX via onnxruntime, MIT)
says whether anybody speaks: no speech, empty text. It hears a quiet word the
loudness rule misses, and typing is not speech to it. A stretch is left out
only when the detector and the loudness rule agree there is nothing: quiet at
the start and end (0.5 s around speech kept), and middle pauses longer than 3 s
are shortened to 1 s. It never cuts inside or right at speech; typing after a
sentence therefore stays in. The model file is fetched once by setup.sh into ~/.mc/models.
Without it, or when it cannot be loaded or run, nothing is cut, the loudness
rule alone decides and the service logs that once; after five minutes the
detector is tried again. /health reports detector on, off or missing.

Runs on the HOST (launchd, see com.mc.stt.plist), not in Docker: MLX needs
Metal, and the Docker VM's RAM budget must not carry models. The backend
container reaches it via host.docker.internal.

Setup + operation: see setup.sh / README.md in this directory.
"""
from __future__ import annotations

import io
import logging
import os
import subprocess
import tempfile
import time
from pathlib import Path

from fastapi import FastAPI, File, Form, UploadFile
from fastapi.responses import JSONResponse

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("mc.stt-server")

MODELS = {
    "whisper": "mlx-community/whisper-large-v3-turbo",
    "parakeet": "mlx-community/parakeet-tdt-0.6b-v3",
}
#: setup.sh always writes the engine into the service (whisper). Without one this
#: is a service set up before there was a choice: its venv has parakeet only.
ENGINE = os.environ.get("STT_ENGINE", "parakeet").strip().lower()
MODEL_ID = MODELS.get(ENGINE, "")
#: The languages spoken here, the most likely one first ("de,en"). Without a
#: language in the request only these are considered. Empty: any language.
LANGUAGES = [x.strip().lower() for x in os.environ.get("STT_LANGUAGES", "").split(",") if x.strip()]
#: Another language than the first needs this many times its probability: with
#: a strong accent the model wavers, and the first is what is mostly spoken.
FIRST_LANGUAGE_BONUS = 4.0
PORT = 8585
# Longest recording accepted, measured on the converted audio (16 kHz mono
# 16-bit = 32000 bytes per second), so it holds for every input format.
MAX_SECONDS = int(os.environ.get("STT_MAX_SECONDS", "600"))
# Speech detection on 30 ms frames: judge windows of 3 s (50% overlap) so the
# room noise floor is local, and require a 150 ms run above it; a click (a few
# frames) or a steady fan does not count.
WINDOW_FRAMES = 100  # 3 s
WINDOW_STEP = 50  # 1.5 s
MIN_RUN_FRAMES = 5  # 150 ms: a short word such as "Stop" must count; a dull thump may too
MIN_CONTRAST_DB = 5.0
MIN_LEVEL_DB = -60.0
# Silero VAD (MIT), loaded from an ONNX file fetched once by setup.sh; never
# downloaded while a request is served. Missing or failing: transcribe as
# before, with no cut, and log that once.
VAD_PATH = Path(os.environ.get("STT_VAD_PATH", str(Path.home() / ".mc" / "models" / "silero_vad.onnx")))
VAD_THRESHOLD = 0.5
VAD_FRAME_SAMPLES = 512  # 32 ms at 16 kHz
# Silero's own default min_speech_duration_ms is 250 ms; that would drop a
# 0.2 s word. Four frames (128 ms) still rejects a single knock frame and
# leaves room for a 0.2 s word where the model wavers below 0.5 for a frame.
VAD_MIN_SPEECH_FRAMES = 4
VAD_KEEP_SAMPLES = 8000  # 0.5 s around speech
VAD_MAX_PAUSE_SAMPLES = 48000  # pauses longer than 3 s become 1 s (twice 0.5 s)
VAD_RETRY_SECONDS = 300  # after a failure, try the detector again after 5 minutes

app = FastAPI(title="MC local STT", docs_url=None, redoc_url=None)
_model = None
_vad_session = None
_vad_loaded = False
_vad_retry_at = 0.0
_vad_failure = None  # None, "missing" or "off"
_vad_logged = False


def _load_model():
    global _model
    if _model is None:
        logger.info("loading %s (first run downloads it) …", MODEL_ID)
        t0 = time.monotonic()
        if ENGINE == "parakeet":
            from parakeet_mlx import from_pretrained

            _model = from_pretrained(MODEL_ID)
        elif ENGINE == "whisper":
            import mlx.core as mx
            from mlx_whisper.transcribe import ModelHolder

            _model = ModelHolder.get_model(MODEL_ID, mx.float16)
        else:
            raise SystemExit(f"STT_ENGINE={ENGINE!r} is unknown, use one of {sorted(MODELS)}")
        logger.info("model ready in %.1fs", time.monotonic() - t0)
    return _model


def _vad_fail(kind, message, *args):
    """Stop using the detector; log one line and try again after a while."""
    global _vad_session, _vad_loaded, _vad_failure, _vad_retry_at, _vad_logged
    _vad_session = None
    _vad_loaded = True
    _vad_failure = kind
    _vad_retry_at = time.monotonic() + VAD_RETRY_SECONDS
    if not _vad_logged:
        _vad_logged = True
        logger.warning(message, *args)
    return None


def _load_vad():
    """Silero VAD session, loaded once, retried after VAD_RETRY_SECONDS on
    failure. ``None`` while unavailable: the service works as before."""
    global _vad_session, _vad_loaded, _vad_failure, _vad_retry_at, _vad_logged
    if _vad_session is not None:
        return _vad_session
    now = time.monotonic()
    if _vad_loaded and now < _vad_retry_at:
        return None
    _vad_loaded = True
    try:
        if not VAD_PATH.is_file():
            return _vad_fail(
                "missing",
                "VAD model missing at %s — run setup.sh; continuing without voice detection",
                VAD_PATH,
            )
        # Off before the runtime initializes, and through the API as well.
        os.environ["ORT_DISABLE_TELEMETRY"] = "1"
        import onnxruntime as ort

        try:
            ort.disable_telemetry_events()
        except AttributeError:  # older onnxruntime without the switch
            pass
        opts = ort.SessionOptions()
        opts.inter_op_num_threads = 1
        opts.intra_op_num_threads = 1
        session = ort.InferenceSession(
            str(VAD_PATH), providers=["CPUExecutionProvider"], sess_options=opts
        )
    except Exception as e:  # noqa: BLE001 — any broken model must not break speech
        return _vad_fail(
            "off",
            "VAD model unavailable (%s: %s) — continuing without voice detection",
            type(e).__name__,
            e,
        )
    _vad_session = session
    _vad_failure = None
    _vad_retry_at = 0.0
    _vad_logged = False
    return _vad_session


def _detector_status() -> str:
    if _vad_session is not None:
        return "on"
    if _vad_failure == "missing":
        return "missing"
    if _vad_failure == "off":
        return "off"
    return "missing" if not VAD_PATH.is_file() else "on"


def _vad_probabilities(samples, session):
    """Speech probability of every 32 ms frame through Silero VAD."""
    import numpy as np

    x = np.asarray(samples, dtype=np.float32).reshape(-1)
    state = np.zeros((2, 1, 128), dtype=np.float32)
    context = np.zeros(64, dtype=np.float32)
    sr = np.array(16000, dtype=np.int64)
    probs = []
    for i in range(0, len(x), VAD_FRAME_SAMPLES):
        chunk = x[i : i + VAD_FRAME_SAMPLES]
        if len(chunk) < VAD_FRAME_SAMPLES:
            chunk = np.pad(chunk, (0, VAD_FRAME_SAMPLES - len(chunk)))
        inp = np.concatenate([context, chunk])[None, :]
        out, state = session.run(None, {"input": inp, "state": state, "sr": sr})
        prob = float(out[0, 0])
        if not 0.0 <= prob <= 1.0:  # also NaN: "no speech" would lose the words
            raise ValueError("the detector answered no probability")
        probs.append(prob)
        context = inp[0, -64:]
    return probs


def speech_flags(samples, session=None):
    """Per-frame speech flags, or ``None`` when the detector is unavailable.
    A speech run needs VAD_MIN_SPEECH_FRAMES frames, so a single-frame knock
    is not speech while a short word (~0.2 s) is."""
    if session is None:
        session = _load_vad()
        if session is None:
            return None
    try:
        probs = _vad_probabilities(samples, session)
    except Exception as e:  # noqa: BLE001 — a broken detector must not break speech
        return _vad_fail(
            "off", "VAD failed (%s: %s) — continuing without voice detection", type(e).__name__, e
        )
    flags = [False] * len(probs)
    i = 0
    while i < len(probs):
        if probs[i] >= VAD_THRESHOLD:
            j = i + 1
            while j < len(probs) and probs[j] >= VAD_THRESHOLD:
                j += 1
            if j - i >= VAD_MIN_SPEECH_FRAMES:
                flags[i:j] = [True] * (j - i)
            i = j
        else:
            i += 1
    return flags


def has_speech(samples, session=None) -> bool:
    """True when the detector finds speech. Without a working detector it
    returns True, so the caller works as before."""
    flags = speech_flags(samples, session)
    return True if flags is None else any(flags)


def trim_quiet(samples, flags):
    """Cut quiet at the start and end to 0.5 s around speech, and shorten
    middle pauses longer than 3 s to 1 s. A stretch is left out only when the
    detector also has no speech there (flags are false) AND nobody_speaks on
    that stretch agrees. Never cuts inside or right at speech."""
    import numpy as np

    arr = np.asarray(samples)
    total = len(arr)
    segments = []
    i = 0
    while i < len(flags):
        if flags[i]:
            j = i + 1
            while j < len(flags) and flags[j]:
                j += 1
            start = i * VAD_FRAME_SAMPLES
            end = min(total, j * VAD_FRAME_SAMPLES)
            if start < total and start < end:
                segments.append((start, end))
            i = j
        else:
            i += 1
    if not segments:
        return arr
    lead_end = max(0, segments[0][0] - VAD_KEEP_SAMPLES)
    cur_start = lead_end if lead_end > 0 and nobody_speaks(arr[:lead_end]) else 0
    tail_start = min(total, segments[-1][1] + VAD_KEEP_SAMPLES)
    keep_end = tail_start if tail_start < total and nobody_speaks(arr[tail_start:]) else total
    keep = []
    for k in range(1, len(segments)):
        prev_end = segments[k - 1][1]
        start = segments[k][0]
        if start - prev_end > VAD_MAX_PAUSE_SAMPLES:
            cut_start = prev_end + VAD_KEEP_SAMPLES
            cut_end = start - VAD_KEEP_SAMPLES
            if cut_start < cut_end and nobody_speaks(arr[cut_start:cut_end]):
                keep.append((cur_start, min(total, cut_start)))
                cur_start = max(0, cut_end)
    keep.append((cur_start, keep_end))
    if len(keep) == 1 and keep[0] == (0, total):
        return arr
    return np.concatenate([arr[a:b] for a, b in keep])


def nobody_speaks(samples) -> bool:
    """Silence, steady noise or a click (16 kHz floats in -1..1): Whisper
    answers such a recording with an invented phrase ("Thank you."), so it is
    not asked. Speech is loud and quiet in turns, for even a short sentence in
    a long silence: in windows of a few seconds a short run of loud frames
    counts, while a click (a few frames) and a steady fan do not."""
    import numpy as np

    frame = 480  # 30 ms
    n = len(samples) // frame
    if n < 4:
        return True
    power = np.mean(np.square(np.asarray(samples[: n * frame], dtype="float64").reshape(n, frame)), axis=1)
    level = 10 * np.log10(power + 1e-12)
    if n > WINDOW_FRAMES:
        starts = list(range(0, n - WINDOW_FRAMES + 1, WINDOW_STEP))
        if starts[-1] != n - WINDOW_FRAMES:
            starts.append(n - WINDOW_FRAMES)
    else:
        starts = [0]
    for start in starts:
        window = level[start : start + WINDOW_FRAMES]
        quiet = np.percentile(window, 10)
        run = 0
        for loud in (window > quiet + MIN_CONTRAST_DB) & (window > MIN_LEVEL_DB):
            run = run + 1 if loud else 0
            if run >= MIN_RUN_FRAMES:
                return False
    return True


def speech_audio(samples, session=None):
    """Audio to transcribe, or ``None`` when nobody speaks. With a working
    detector, the detector alone decides that: the loudness rule hears typing
    and misses a soft word. Quiet at the start and end is left out (0.5 s around speech
    kept) and middle pauses longer than 3 s become 1 s only where both rules
    agree there is nothing. Without or on failure of the detector nothing is
    cut and the loudness rule alone decides."""
    flags = speech_flags(samples, session)
    if flags is None:
        return None if nobody_speaks(samples) else samples
    if not any(flags):
        return None
    return trim_quiet(samples, flags)


def speech_present(samples) -> bool:
    """The detector decides; without one, the loudness rule."""
    flags = speech_flags(samples)
    if flags is None:
        return not nobody_speaks(samples)
    return any(flags)


def choose_language(probabilities: dict[str, float], languages: list[str]) -> str | None:
    """The language of a recording among those spoken here; the first one
    unless another is clearly ahead. ``None``: let the model guess."""
    known = [x for x in languages if x in probabilities]
    if not known:
        return None
    best = max(known, key=probabilities.__getitem__)
    return best if probabilities[best] > FIRST_LANGUAGE_BONUS * probabilities[known[0]] else known[0]


def _whisper(wav: Path, language: str | None) -> str:
    import mlx.core as mx
    import mlx_whisper
    from mlx_whisper import audio as wa
    from mlx_whisper.tokenizer import LANGUAGES as SPOKEN

    model = _load_model()
    samples = wa.load_audio(str(wav))
    samples = speech_audio(samples)
    if samples is None:
        return ""
    if language not in SPOKEN:
        language = LANGUAGES[0] if len(LANGUAGES) == 1 else None
    if language is None and LANGUAGES:
        mel = wa.log_mel_spectrogram(samples, n_mels=model.dims.n_mels, padding=wa.N_SAMPLES)
        first = wa.pad_or_trim(mel, wa.N_FRAMES, axis=-2).astype(mx.float16)
        language = choose_language(model.detect_language(first)[1], LANGUAGES)
    # Each window on its own: carried-over text makes Whisper repeat itself.
    return mlx_whisper.transcribe(
        samples, path_or_hf_repo=MODEL_ID, language=language, condition_on_previous_text=False
    )["text"]


def _transcribe(wav: Path, language: str | None) -> str:
    if ENGINE == "whisper":
        return _whisper(wav, language).strip()
    return (_load_model().transcribe(str(wav)).text or "").strip()


def _to_wav(data: bytes, suffix: str) -> Path:
    """Any container Slack/Telegram sends (m4a, ogg, mp4) -> 16 kHz mono wav.

    The engines want a file path and standard PCM. ffmpeg (Homebrew) does
    the conversion; afconvert would cover m4a but not ogg/opus, so one tool
    for everything wins.
    """
    src = tempfile.NamedTemporaryFile(suffix=suffix or ".bin", delete=False)
    src.write(data)
    src.close()
    # Never derive the target from the source name: a .wav upload would be
    # converted onto itself and then deleted.
    dst = Path(src.name + ".out.wav")
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", src.name,
             "-ar", "16000", "-ac", "1", str(dst)],
            check=True, timeout=120,
        )
    finally:
        Path(src.name).unlink(missing_ok=True)
    return dst


@app.get("/health")
async def health():
    _load_vad()  # retries after VAD_RETRY_SECONDS when a failure is due
    return {
        "ok": True,
        "model": MODEL_ID,
        "loaded": _model is not None,
        "detector": _detector_status(),
    }


@app.post("/v1/audio/transcriptions")
async def transcribe(
    file: UploadFile = File(...), model: str = Form(""), language: str = Form("")
):
    """OpenAI-shape: multipart file in, ``{"text": …}`` out.

    Errors come back as JSON with a 500 — the MC side treats any failure as
    "no transcript" and tells the operator in the channel, so the contract
    here is only: never hang, never return half an answer as success.
    """
    data = await file.read()
    if not data:
        return JSONResponse({"error": "empty file"}, status_code=400)

    wav = None
    try:
        suffix = Path(file.filename or "audio.bin").suffix
        wav = _to_wav(data, suffix)
        if (wav.stat().st_size - 44) / 32000 > MAX_SECONDS:
            return JSONResponse({"error": "too long"}, status_code=413)
        text = _transcribe(wav, language.strip().lower().split("-")[0] or None)
        logger.info("transcribed %dKB (%s) -> %d chars", len(data) // 1024,
                    file.filename, len(text))
        return {"text": text}
    except subprocess.CalledProcessError:
        # ffmpeg could not read it: the recording is the problem, not us.
        return JSONResponse({"error": "unreadable"}, status_code=400)
    except Exception as e:  # noqa: BLE001 — one bad clip must not kill the server
        logger.exception("transcription failed")
        return JSONResponse({"error": type(e).__name__}, status_code=500)
    finally:
        if wav is not None:
            wav.unlink(missing_ok=True)


if __name__ == "__main__":
    import uvicorn

    _load_model()  # fail fast at startup, not on the first voice message
    _load_vad()  # logs once when the file is missing; service works without it
    uvicorn.run(app, host="127.0.0.1", port=PORT)
