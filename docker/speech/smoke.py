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

#: Fixed before the first run against them, by a second person, and not changed
#: to suit a result. Only "normal" has a limit; the others are reported, they
#: show where the small model ends.
SENTENCES = {
    "de": {
        "normal": [
            "Kannst du bitte nachsehen, ob die Sicherung von gestern Abend durchgelaufen ist?",  # lang-de-ok
            "Wenn es morgen regnet, verschieben wir das Treffen auf Donnerstag und sagen allen Bescheid.",  # lang-de-ok
            "Ich habe den Schlüssel in der Küche vergessen, deshalb komme ich etwas später.",  # lang-de-ok
            "Die Rechnung stimmt nicht, da fehlt noch der Rabatt für die zweite Lieferung.",  # lang-de-ok
        ],
        "technical": [
            "Starte den Docker-Container neu und prüfe danach die Logs vom Backend.",  # lang-de-ok
            "Der Pull Request ist noch offen, weil der Test für die Datenbankmigration fehlschlägt.",  # lang-de-ok
            "Leg bitte einen neuen Branch an und mach ein Update von Python und Postgres.",  # lang-de-ok
            "Power BI zeigt die Kennzahl falsch an, die Abfrage in SQL liefert aber das richtige Ergebnis.",  # lang-de-ok
        ],
        "numbers": [
            "Der Termin ist am dritten Februar um vierzehn Uhr dreißig.",  # lang-de-ok
            "Wir brauchen fünfundzwanzig Schrauben und zwölf Winkel.",  # lang-de-ok
            "Das kostet hundertachtzig Franken im Monat.",  # lang-de-ok
            "Version zwei Punkt vier kam vor drei Wochen heraus.",  # lang-de-ok
        ],
        "mixed": [
            "Schick mir bitte das Meeting-Protokoll, and please keep it short.",  # lang-de-ok
            "Der Kunde hat geschrieben: we need this by Friday, also bitte heute noch antworten.",  # lang-de-ok
            "Mach mal ein Backup und dann let's go.",  # lang-de-ok
        ],
        "very short": [
            "Ja.",  # lang-de-ok
            "Nein, danke.",  # lang-de-ok
            "Stopp.",  # lang-de-ok
            "Weiter machen.",  # lang-de-ok
            "Alles klar.",  # lang-de-ok
            "Mach ein Update.",  # lang-de-ok
        ],
    },
    "en": {
        "normal": [
            "Could you check whether last night's backup finished without problems?",
            "If it rains tomorrow we will move the meeting to Thursday and let everyone know.",
            "I left my keys in the kitchen, so I will be a little late.",
            "The invoice is wrong, the discount for the second delivery is missing.",
        ],
        "technical": [
            "Restart the Docker container and then check the logs of the backend.",
            "The pull request is still open because the database migration test fails.",
            "Please create a new branch and update Python and Postgres.",
            "Power BI shows the wrong figure, but the SQL query returns the right result.",
        ],
        "numbers": [
            "The appointment is on the third of February at half past two.",
            "We need twenty five screws and twelve brackets.",
            "That costs one hundred and eighty dollars a month.",
            "Version two point four came out three weeks ago.",
        ],
        "mixed": [
            "Please send the report to Herr Müller in Zürich before lunch.",  # lang-de-ok
            "The street is called Bahnhofstrasse, please write that down.",
            "She said guten Morgen and then started the presentation.",  # lang-de-ok
        ],
        "very short": [
            "Yes.",
            "No, thanks.",
            "Stop.",
            "Carry on.",
            "All right.",
            "Run the update.",
        ],
    },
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

    def written(sentences, recordings, name="a.wav", target=None):
        wrong = total = 0
        for text, recording in zip(sentences, recordings, strict=True):
            if target:
                recording = recode(recording, *target)
            status, answer = hear(recording, name)
            errors = wrong_words(words(text), words(answer.get("text", ""))) if status == 200 else len(words(text))
            if errors:
                print(f"      said: {text}\n      heard: {answer}", flush=True)
            wrong += errors
            total += len(words(text))
        return wrong, total

    # Judged over the three containers of a language together, each spoken anew:
    # 156 words. With 52 one misheard sentence made a run red by chance; over 45
    # runs the three together had at most 7 wrong, the tiny model 8 or more in
    # German. It is close on both sides: a better test needs more sentences.
    for language, categories in SENTENCES.items():
        for category, sentences in categories.items():
            wrong = total = 0
            for name, target in formats if category == "normal" else formats[:1]:
                recordings = [speak(text, language) for text in sentences]
                started = time.monotonic()
                errors, count = written(sentences, recordings, name, target)
                wrong, total = wrong + errors, total + count
                print(f"info  {language} {category} {name}: {errors}/{count} wrong words, "
                      f"{(time.monotonic() - started) / len(sentences):.1f}s each", flush=True)
            if category == "normal":
                rate = 100 * wrong / total
                check(f"{language}: at most 5 % wrong words", rate <= 5, f"{rate:.1f} % ({wrong}/{total})")

    # One short sentence in a long quiet room, in front of it and behind it.
    for language, sentence in (("de", SENTENCES["de"]["normal"][0]), ("en", SENTENCES["en"]["normal"][0])):
        spoken = speak(sentence, language)
        with av.open(io.BytesIO(spoken)) as source:
            to16k = av.AudioResampler(format="s16", layout="mono", rate=16000)
            samples = np.concatenate([out.to_ndarray().reshape(-1) for frame in [*source.decode(audio=0), None]
                                      for out in to16k.resample(frame)])
        quiet = np.random.default_rng(1).normal(0, 30, 16000 * 60)
        for where, parts in (("before", (quiet, samples)), ("after", (samples, quiet))):
            status, answer = hear(pcm_wav(np.concatenate(parts)))
            rate = 100 * wrong_words(words(sentence), words(answer.get("text", ""))) / len(words(sentence))
            check(f"{language}: sentence with 60 s of quiet {where} it", answer.get("language") == language and rate <= 20,
                  f"{rate:.0f} % wrong, {answer}" if rate else "")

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
