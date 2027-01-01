"""The local speech service (``scripts/tts-server``): OpenAI-shaped, on the
operator's own machine.

This module talks to ONE address, ``settings.tts_base_url``, and to nothing
else. It has no key, sends no key and knows no other provider, so a service
that is off is "off", never a reason to try somewhere else.
"""
from __future__ import annotations

import logging

import httpx

from app.config import settings
from app.services.speech import Failed, TooLong, Unavailable

logger = logging.getLogger("mc.speech")

_CONNECT_S = 3.0


def _transport() -> httpx.AsyncBaseTransport | None:
    """Tests replace this; production uses the default transport."""
    return None


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=_transport(),
        timeout=httpx.Timeout(float(settings.speech_timeout_s), connect=_CONNECT_S),
        follow_redirects=False,
    )


def _base() -> str:
    base = (settings.tts_base_url or "").strip().rstrip("/")
    if not base:
        raise Unavailable("service_off")
    return base


def _is_wav(data: bytes) -> bool:
    return len(data) > 44 and data[:4] == b"RIFF" and data[8:12] == b"WAVE"


# Addresses of speech servers that refused the optional `language` field once
# with 400/422 and then answered without it. Process-local, keyed by address.
_NO_LANGUAGE: set[str] = set()


class LocalTextToSpeech:
    name = "local"

    async def speak(self, text: str, language: str | None = None) -> bytes:
        base = _base()
        url = f"{base}/audio/speech"
        payload = {"input": text, "response_format": "wav"}
        sends_language = bool(language) and base not in _NO_LANGUAGE
        if sends_language:
            # The optional field the speech server reads for the voice. Older
            # servers ignore an unknown field; strict ones get one retry below.
            payload["language"] = language
        retried = False
        try:
            async with _client() as http:
                r = await http.post(url, json=payload)
                if sends_language and r.status_code in (400, 422):
                    retried = True
                    r = await http.post(url, json={"input": text, "response_format": "wav"})
        except httpx.ReadTimeout as exc:
            logger.warning("local speech service took longer than %.0f s", settings.speech_timeout_s)
            raise Unavailable("service_slow") from exc
        except httpx.HTTPError as exc:  # also when it goes away in the middle
            logger.warning("local speech service unreachable: %s", type(exc).__name__)
            raise Unavailable("service_off") from exc
        if r.status_code == 413:
            raise TooLong("too_long")
        if r.status_code >= 400:
            logger.warning("local speech service answered %s", r.status_code)
            raise Failed("speech_failed")
        if not _is_wav(r.content):
            raise Failed("speech_failed")
        if retried:
            _NO_LANGUAGE.add(base)
        return r.content

    async def available(self) -> bool:
        try:
            base = _base()
        except Unavailable:
            return False
        root = base[: -len("/v1")] if base.endswith("/v1") else base
        try:
            async with _client() as http:
                r = await http.get(f"{root}/health", timeout=httpx.Timeout(2.0))
        except httpx.HTTPError:
            return False
        return r.status_code == 200
