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

## Limits of what is measured

All acceptance recordings are made by the service's own Piper voices. Numbers
come back as digits, and technical or mixed-language sentences show where the
small model ends; `smoke.py` prints both.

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

### Open before any image is published: Intel MKL on amd64

The amd64 wheel of `ctranslate2` links Intel oneAPI Math Kernel Library
statically ([build script](https://github.com/OpenNMT/CTranslate2/blob/v4.9.5/python/tools/prepare_build_environment_linux.sh),
`install_mkl.sh`). oneMKL is under the
[Intel Simplified Software License](https://www.intel.com/content/www/us/en/developer/articles/license/end-user-license-agreement.html):
binary redistribution only, without modification, no reverse engineering. GPL-3.0
(section 10) allows no further restrictions, and Piper (GPL) is imported into the
same process. Read that way, **the amd64 image must not be published as it is**;
this is a reading of the texts, not legal advice. The arm64 wheel uses OpenBLAS
and Ruy and is not affected.

The way out: build `ctranslate2` for amd64 with `-DWITH_MKL=OFF -DWITH_DNNL=ON`
in this image. `CT2_USE_MKL=0` takes the same oneDNN path in today's image: on an
Intel Core Ultra 5 it was 4 to 15 % slower and heard as well. Running Piper in a process of its own
would separate it from MKL, but leaves this project's own code linked to it.
