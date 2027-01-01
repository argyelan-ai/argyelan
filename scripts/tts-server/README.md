# Local TTS server: answers read aloud on your own machine

The chat can read an answer aloud. With this server the voice is made
**locally**: the text never leaves the machine, and no key is needed.

- **Engine**: [Piper](https://github.com/OHF-Voice/piper1-gpl), a small neural
  voice on the CPU. Default voices: `de_DE-thorsten-medium` for German and
  `en_US-ljspeech-medium` for English (public-domain LJSpeech data; about 63 MB
  each). Both are pinned to revision
  `8d2c956a41f53fda9e69322732b123196795ab29` of `rhasspy/piper-voices` by
  `setup.sh`. The voice is chosen by the optional `language` field of the
  request (`"de"` or `"en"`); an old client that sends none gets German. A
  server without both English files keeps the German voice for everything, as
  before. The first sound comes after about 0.05 s; 24 s of speech takes about
  0.6 s to make.
- **Licence note**: the Piper engine is GPL-3.0. It runs here as **its own
  process** and is not part of MC. Do not copy it into the MC code.
- **Protocol**: `POST /v1/audio/speech` (`{"input": "..."}`, answers `audio/wav`)
  and `GET /health`, on port `8587`, bound to `127.0.0.1` (not exposed on LAN or
  Tailscale). The backend container reaches it as `host.docker.internal`.
- **The voice files are not in the repository** and are never downloaded while a
  request is served. `setup.sh` fetches both once into `~/.mc/voices/`; the
  server refuses to start without the German one. To use other Piper voices, put
  their `.onnx` and `.onnx.json` there and set `TTS_VOICE_PATH` (German) and
  `TTS_VOICE_PATH_EN` (English).
- **Why on the host, not in Docker**: it keeps the Docker VM's small RAM budget
  free, and it runs via launchd like the other host services.

## Requirements

- Python 3.12, internet for `setup.sh` (voice file and Python packages)

## Setup

```bash
./setup.sh
```

Creates the venv, fetches both voices, registers and starts the launchd service
`com.mc.tts`, then runs a **self-test** (one German and one English sentence,
checks both answers are wav files).

Then point MC at it, in the MC `.env`:

```
TTS_BASE_URL=http://host.docker.internal:<port>/v1
```

(`<port>` is `TTS_PORT` of the service, 8587 unless you changed it) and restart the backend and the worker
(`docker compose -p mission-control up -d backend mc-worker`).

If the service is off, the chat button says so. It never falls back to another
voice and never to a cloud service.

## Operations

```bash
curl http://127.0.0.1:8587/health            # {"ok": true, ...}
tail -f ~/.mc/logs/tts-server.log            # logs
launchctl unload ~/Library/LaunchAgents/com.mc.tts.plist   # stop
launchctl load ~/Library/LaunchAgents/com.mc.tts.plist     # start
```

`TTS_MAX_CHARS` (default 6000) is the longest text the service accepts.
