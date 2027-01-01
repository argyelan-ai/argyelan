"""Acceptance of the built image with real models and no network.

Runs INSIDE the running container, so it needs neither a published port nor a
network: ``docker exec -i <container> python - < smoke.py``.

Every recording is made by the service's own Piper voices. That proves the
whole path works; it says nothing about how well a person is understood.
"""
from __future__ import annotations

import io
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request
import uuid
import wave

import av
import numpy as np

URL = "http://127.0.0.1:8585"

PARAGRAPHS = {
    "de": [
        "Guten Morgen. Bitte erinnere mich heute an die Besprechung mit dem ganzen Team.",  # lang-de-ok
        "Der Server wurde heute neu gestartet und läuft seit heute Mittag wieder ohne Fehler.",  # lang-de-ok
        "Ich möchte morgen früh eine kurze Zusammenfassung der letzten Woche lesen.",  # lang-de-ok
        "Kannst du mir sagen, wie viele Aufgaben noch offen sind und was zuerst kommt?",  # lang-de-ok
    ],
    "en": [
        "Good morning. Please remind me about the meeting with the whole team this afternoon.",
        "The server was restarted today and has been running since noon without any errors.",
        "Tomorrow morning I would like to read a short summary of the last week.",
        "Can you tell me how many tasks are still open and which one comes first?",
    ],
}
SHORT = {
    "de": [
        "Bitte öffne die Einstellungen.", "Wie spät ist es jetzt?", "Das hat gut funktioniert.",  # lang-de-ok
        "Schick mir den Bericht.", "Wir sehen uns morgen.", "Der Drucker ist fertig.",  # lang-de-ok
        "Mach das Licht bitte aus.", "Ich brauche noch etwas Zeit.", "Zeig mir die neuen Nachrichten.",  # lang-de-ok
        "Das Update läuft gerade.",  # lang-de-ok
    ],
    "en": [
        "Please open the settings.", "What time is it now?", "That worked really well.",
        "Send me the report.", "We will meet tomorrow.", "The printer is finished.",
        "Please turn off the light.", "I need a little more time.", "Show me the new messages.",
        "The update is running now.",
    ],
}


def call(path: str, body: bytes | None = None, kind: str = "application/json"):
    request = urllib.request.Request(URL + path, data=body, headers={"content-type": kind})
    try:
        with urllib.request.urlopen(request, timeout=600) as answer:
            return answer.status, answer.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def speak(text: str, language: str) -> bytes:
    status, audio = call("/v1/audio/speech", json.dumps({"input": text, "language": language}).encode())
    assert status == 200, (status, audio)
    return audio


def hear(recording: bytes, name: str = "a.wav", language: str = ""):
    boundary = uuid.uuid4().hex
    body = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="language"\r\n\r\n{language}\r\n'
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n\r\n'
    ).encode() + recording + f"\r\n--{boundary}--\r\n".encode()
    status, answer = call("/v1/audio/transcriptions", body, f"multipart/form-data; boundary={boundary}")
    return status, json.loads(answer)


def recode(recording: bytes, container: str, codec: str, rate: int) -> bytes:
    """The formats browsers record: mp4/aac (iPhone) and webm/opus."""
    out = io.BytesIO()
    with av.open(io.BytesIO(recording)) as source, av.open(out, "w", format=container) as target:
        stream = target.add_stream(codec, rate=rate, layout="mono")
        resampler = av.AudioResampler(format=stream.format, layout="mono", rate=rate,
                                      frame_size=stream.frame_size or None)
        for frame in [*source.decode(audio=0), None]:
            for piece in resampler.resample(frame):
                target.mux(stream.encode(piece))
        target.mux(stream.encode(None))
    return out.getvalue()


def words(text: str) -> list[str]:
    return re.findall(r"\w+", text.lower())


def wrong_words(expected: list[str], got: list[str]) -> int:
    """Word edit distance."""
    row = list(range(len(got) + 1))
    for i, want in enumerate(expected, 1):
        diagonal, row[0] = row[0], i
        for j, have in enumerate(got, 1):
            diagonal, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, diagonal + (want != have))
    return row[-1]


def pcm_wav(samples: np.ndarray, rate: int = 16000) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(samples.astype("<i2").tobytes())
    return out.getvalue()


def main() -> int:
    failures: list[str] = []

    def check(name: str, passed: bool, detail: str = "") -> None:
        print(("ok    " if passed else "FAIL  ") + name, detail, flush=True)
        if not passed:
            failures.append(name)

    check("not root", os.getuid() != 0, f"uid {os.getuid()}")
    try:
        socket.create_connection(("1.1.1.1", 443), timeout=3).close()
        check("no network", False, "reached the internet")
    except OSError:
        check("no network", True)

    health = json.loads(call("/health")[1])
    ready = [health["stt"], health["detect"], *health["voices"].values()]
    check("every part ready", ready == ["ready"] * 4, json.dumps(health))

    formats = [("a.wav", None), ("a.m4a", ("mp4", "aac", 44100)), ("a.webm", ("webm", "libopus", 48000))]
    for language, paragraphs in PARAGRAPHS.items():
        recordings = [speak(text, language) for text in paragraphs]
        for name, target in formats:
            wrong = total = 0
            started = time.monotonic()
            for text, recording in zip(paragraphs, recordings, strict=True):
                if target:
                    recording = recode(recording, *target)
                status, answer = hear(recording, name)
                got = words(answer.get("text", ""))
                errors = wrong_words(words(text), got) if status == 200 else len(words(text))
                if errors:
                    print(f"      heard: {answer}", flush=True)
                wrong += errors
                total += len(words(text))
            rate = 100 * wrong / total
            check(f"{language} {name}: at most 5 % wrong words", rate <= 5,
                  f"{rate:.1f} % ({wrong}/{total}), {(time.monotonic() - started) / len(paragraphs):.1f}s each")

    right = 0
    for language, sentences in SHORT.items():
        for sentence in sentences:
            heard = hear(speak(sentence, language))[1]
            if heard.get("language") == language:
                right += 1
            else:
                print(f"      {language}: {sentence!r} -> {heard}", flush=True)
    check("20 short sentences, right language", right == 20, f"{right}/20")

    noise = np.random.default_rng(1).normal(0, 300, 16000 * 5)
    for name, samples in (("silence", np.zeros(16000 * 5)), ("steady noise", noise)):
        status, answer = hear(pcm_wav(samples))
        check(f"{name} gives no text", status == 200 and answer["text"] == "", str(answer))
    for name, data in (("random bytes", os.urandom(4000)), ("cut header", b"RIFF1234WAVEfmt ")):
        status, answer = hear(data)
        check(f"broken file ({name}) is unreadable", (status, answer) == (400, {"error": "unreadable"}),
              f"{status} {answer}")
    status, answer = hear(pcm_wav(np.zeros(16000 * 601)))
    check("over 10 minutes is refused", status == 413, f"{status} {answer}")

    print("FAILED: " + ", ".join(failures) if failures else "all checks passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
