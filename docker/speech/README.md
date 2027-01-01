# Speech service

Dictation and reading aloud in one container, for machines without a Mac. Same
interface as [`scripts/stt-server`](../../scripts/stt-server) and
[`scripts/tts-server`](../../scripts/tts-server). It is not part of the compose
file yet and no published image exists.

## Try it by hand

```bash
python3 docker/speech/fetch_models.py ~/speech-models   # about 0.7 GB, checked by checksum
docker build -t mc-speech docker/speech
docker run -d --name speech --network none --read-only -v ~/speech-models:/models:ro mc-speech
docker exec -i speech python - < docker/speech/smoke.py
```

## Interface (port 8585)

| Request | Answer |
|---|---|
| `GET /health` | always 200: `stt`, `detect`, `voices.de`, `voices.en`, each `ready` or `model_missing` |
| `POST /v1/audio/transcriptions` (`file`, optional `language`) | `{"text", "language"}`; 400 `unreadable`, 413 `too long`, 503 `model_missing` |
| `POST /v1/audio/speech` (`input`, optional `language` `de`/`en`) | a wav file; 413 `too long`, 503 `model_missing` |

There is no key: the service is meant for an internal network only.

## Models (`/models`, read-only)

```
stt/      model.bin, config.json, tokenizer.json, vocabulary.*, preprocessor_config.json if the repository has one
detect/   the same for Whisper tiny (optional; without it stt/ tells the language, slower)
voices/   de.onnx, de.onnx.json, en.onnx, en.onnx.json
```

The service runs as uid 10001, so folders need to be readable for everyone
(0755, files 0644). Write a file under another name and rename it when whole.

## Settings

| Variable | Default | |
|---|---|---|
| `SPEECH_LANGUAGES` | `de,en` | usually spoken first. At least two are always compared; only a `language` in the request forces one |
| `SPEECH_THREADS` | up to 4 | threads of the models; use this instead of a CPU limit |
| `SPEECH_MAX_SECONDS` / `SPEECH_MAX_BYTES` / `SPEECH_MAX_CHARS` | 600 / 25 MiB / 6000 | |

Dictations run one after the other. Recordings stay in memory; neither they nor
any text is written to disk or to the log.

## Updating the packages

`requirements.in` holds the pins; `requirements.lock` is written from it:

```bash
cd docker/speech
uv pip compile requirements.in --universal --python-version 3.12 --generate-hashes -o requirements.lock
```

## Licences

| Part | Licence |
|---|---|
| Piper (`piper-tts`, with eSpeak NG) | GPL-3.0-or-later, [source](https://github.com/OHF-Voice/piper1-gpl) |
| FFmpeg libraries inside the `av` wheel, with x264 and x265 | GPL, [source and build](https://github.com/PyAV-Org/pyav-ffmpeg) |
| faster-whisper, CTranslate2, onnxruntime, FastAPI | MIT |
| PyAV, uvicorn | BSD-3-Clause |
| Whisper small and tiny (Systran conversions) | MIT |
| German voice `de_DE-thorsten-medium` | dataset CC0 |
| English voice `en_US-ljspeech-medium` | dataset public domain |

The GPL parts fit this project's AGPL-3.0. Publishing the image means offering
their source as well; the links above name it.
