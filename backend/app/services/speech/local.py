"""The local speech service (``scripts/tts-server``): OpenAI-shaped, on the
operator's own machine.

This module talks to ONE address: the operator's ``settings.tts_base_url``,
or the built-in speech container when that setting is empty. It has no key,
sends no key and knows no other provider, so a service that is off is "off",
never a reason to try somewhere else.
"""
from __future__ import annotations

import logging

import httpx

from app.config import settings
from app.services import speech_service
from app.services.speech import Failed, TooLong, Unavailable

logger = logging.getLogger("mc.speech")

_CONNECT_S = 3.0


def _transport() -> httpx.AsyncBaseTransport | None:
    """Tests replace this; production uses the default transport."""
    return None


def _client(connect_s: float = _CONNECT_S, *, ours: bool = False) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        trust_env=not ours,  # a proxy of the machine cannot reach the built-in container
        transport=_transport(),
        timeout=httpx.Timeout(float(settings.speech_timeout_s), connect=connect_s),
        follow_redirects=False,
    )


def _address() -> tuple[str, bool]:
    return speech_service.address(settings.tts_base_url)


def _base() -> str:
    return _address()[0]


def _is_wav(data: bytes) -> bool:
    return len(data) > 44 and data[:4] == b"RIFF" and data[8:12] == b"WAVE"


# Addresses of speech servers that refused the optional `language` field once
# with 400/422 and then answered without it. Process-local, keyed by address.
_NO_LANGUAGE: set[str] = set()


class LocalTextToSpeech:
    name = "local"

    def __init__(self):
        self._health_result: tuple[bool, str | None] | None = None

    async def speak(self, text: str, language: str | None = None) -> bytes:
        base, fallback = _address()
        if fallback:
            ok, why = await speech_service.verify_our_service(_client, base)
            if not ok:
                raise Unavailable(why or "not_set_up")
        url = f"{base}/audio/speech"
        payload = {"input": text, "response_format": "wav"}
        sends_language = bool(language) and base not in _NO_LANGUAGE
        if sends_language:
            # The optional field the speech server reads for the voice. Older
            # servers ignore an unknown field; strict ones get one retry below.
            payload["language"] = language
        retried = False
        try:
            async with _client(speech_service.HEALTH_CONNECT_TIMEOUT_S if fallback else _CONNECT_S, ours=fallback) as http:
                r = await http.post(url, json=payload)
                if sends_language and r.status_code in (400, 422):
                    retried = True
                    r = await http.post(url, json={"input": text, "response_format": "wav"})
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            logger.warning("local speech service unreachable: %s", type(exc).__name__)
            if fallback:
                speech_service.remember_not_there(base)
                raise Unavailable("not_set_up") from exc
            raise Unavailable("service_off") from exc
        except httpx.ReadTimeout as exc:
            logger.warning("local speech service took longer than %.0f s", settings.speech_timeout_s)
            raise Unavailable("service_slow") from exc
        except httpx.HTTPError as exc:  # also when it goes away in the middle
            logger.warning("local speech service unreachable: %s", type(exc).__name__)
            raise Unavailable("service_off") from exc
        if r.status_code == 413:
            raise TooLong("too_long")
        if r.status_code == 503 and speech_service.error_code(r) == "model_missing":
            raise Unavailable("not_set_up")
        if r.status_code >= 400:
            logger.warning("local speech service answered %s", r.status_code)
            raise Failed("speech_failed")
        if not _is_wav(r.content):
            raise Failed("speech_failed")
        if retried:
            _NO_LANGUAGE.add(base)
        return r.content

    async def _health(self) -> tuple[bool, str | None]:
        if self._health_result is None:
            base, fallback = _address()
            self._health_result = await speech_service.probe_health(
                _client, base, fallback=fallback, kind="voices"
            )
        return self._health_result

    async def available(self) -> bool:
        return (await self._health())[0]

    async def unavailable_reason(self) -> str | None:
        return (await self._health())[1]
