"""The local speech service (``scripts/stt-server``): OpenAI-shaped, on the
operator's own machine.

This module talks to ONE address: the operator's ``settings.stt_base_url``,
or the built-in speech container when that setting is empty. It has no key,
sends no key and knows no other provider — so a service that is off is "off",
never a reason to try somewhere else.
"""
from __future__ import annotations

import logging

import httpx

from app.config import settings
from app.services import speech_service
from app.services.dictation import Failed, TooLong, Unavailable, Unreadable

logger = logging.getLogger("mc.dictation")

# The service converts by file ending (ffmpeg on its host), so the ending is
# set from the content type the browser reports: an iPhone sends mp4/aac,
# other browsers webm/opus.
_ENDINGS = {
    "audio/mp4": "m4a",
    "audio/x-m4a": "m4a",
    "audio/m4a": "m4a",
    "audio/aac": "aac",
    "audio/webm": "webm",
    "video/webm": "webm",
    "audio/ogg": "ogg",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
}
_CONNECT_S = 3.0
_READ_S = 120.0


def ending_for(content_type: str | None) -> str | None:
    base = (content_type or "").split(";")[0].strip().lower()
    return _ENDINGS.get(base)


def _transport() -> httpx.AsyncBaseTransport | None:
    """Tests replace this; production uses the default transport."""
    return None


def _client(connect_s: float = _CONNECT_S, *, ours: bool = False) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        trust_env=not ours,  # a proxy of the machine cannot reach the built-in container
        transport=_transport(),
        timeout=httpx.Timeout(_READ_S, connect=connect_s),
        follow_redirects=False,
    )


def _address() -> tuple[str, bool]:
    return speech_service.address(settings.stt_base_url)


def _base() -> str:
    return _address()[0]


class LocalSpeechToText:
    name = "local"
    where = "home"
    live = False

    def __init__(self):
        self._health_result: tuple[bool, str | None] | None = None

    async def transcribe(
        self, audio: bytes, *, filename: str, language: str | None = None
    ) -> str:
        base, fallback = _address()
        if fallback:
            ok, why = await speech_service.verify_our_service(_client, base)
            if not ok:
                raise Unavailable(why or "not_set_up")
        url = f"{base}/audio/transcriptions"
        data = {"model": (settings.stt_model or "").strip()}
        if language:
            data["language"] = language
        try:
            async with _client(speech_service.HEALTH_CONNECT_TIMEOUT_S if fallback else _CONNECT_S, ours=fallback) as http:
                r = await http.post(url, data=data, files={"file": (filename, audio)})
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            logger.warning("local speech service unreachable: %s", type(exc).__name__)
            if fallback:
                speech_service.remember_not_there(base)
                raise Unavailable("not_set_up") from exc
            raise Unavailable("service_off") from exc
        except httpx.ReadTimeout as exc:
            logger.warning("local speech service took longer than %.0f s", _READ_S)
            raise Unavailable("service_slow") from exc
        except httpx.HTTPError as exc:  # also when it goes away in the middle of the upload
            logger.warning("local speech service unreachable: %s", type(exc).__name__)
            raise Unavailable("service_off") from exc
        if r.status_code == 400:
            raise Unreadable("unreadable")
        if r.status_code == 413:
            raise TooLong("too_long")
        if r.status_code == 503 and speech_service.error_code(r) == "model_missing":
            raise Unavailable("not_set_up")
        if r.status_code >= 400:
            logger.warning("local speech service answered %s", r.status_code)
            raise Failed("transcription_failed")
        try:
            answer = r.json()
        except ValueError as exc:
            raise Failed("transcription_failed") from exc
        text = answer.get("text") if isinstance(answer, dict) else None
        if not isinstance(text, str):
            raise Failed("transcription_failed")
        return text.strip()

    async def _health(self) -> tuple[bool, str | None]:
        if self._health_result is None:
            base, fallback = _address()
            self._health_result = await speech_service.probe_health(
                _client, base, fallback=fallback, kind="stt"
            )
        return self._health_result

    async def available(self) -> bool:
        return (await self._health())[0]

    async def unavailable_reason(self) -> str | None:
        return (await self._health())[1]
