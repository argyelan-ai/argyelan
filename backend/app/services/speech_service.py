"""The address and health contract of the built-in speech container.

Dictation and reading aloud both fall back to ONE service when the operator
has set no address of their own (``stt_base_url`` / ``tts_base_url``): the
``speech`` container from ``docker/speech``. The fallback lives here, once;
the provider settings stay empty and the channel voice-note chain
(``voice_transcription``) never sees it.

The container's ``/health`` answers 200 with ``stt`` and ``voices``; the Mac
services know neither field, and a missing field means "available" exactly as
a bare 200 did before. A name that cannot be resolved is not asked again for
a few seconds, so an installation without the container does not wait on
every page load.
"""
from __future__ import annotations

import time

import httpx

#: The chat's speech service when the operator configured no address.
SPEECH_SERVICE_BASE_URL = "http://speech:8585/v1"
#: A name that does not exist must not hold a status request longer than this.
HEALTH_CONNECT_TIMEOUT_S = 1.0
#: How long a failed lookup of the fallback name is remembered.
NOT_THERE_TTL_S = 5.0
#: Keyed by internal base URL, value is the monotonic time it expires.
_not_there: dict[str, float] = {}


def _now() -> float:
    return time.monotonic()


def address(configured: str | None) -> tuple[str, bool]:
    """The effective base URL and whether it is the internal fallback."""
    base = (configured or "").strip().rstrip("/")
    if base:
        return base, False
    return SPEECH_SERVICE_BASE_URL.strip().rstrip("/"), True


def health_url(base: str) -> str:
    root = base[: -len("/v1")] if base.endswith("/v1") else base
    return f"{root}/health"


def forget_not_there() -> None:
    """Forget remembered lookup failures (used by tests and a settings change)."""
    _not_there.clear()


def is_not_there(base: str) -> bool:
    until = _not_there.get(base)
    if until is None:
        return False
    if _now() < until:
        return True
    _not_there.pop(base, None)
    return False


def remember_not_there(base: str) -> None:
    _not_there[base] = _now() + NOT_THERE_TTL_S


def health_available(payload: object, kind: str) -> bool:
    """Whether a 200 health payload says the asked capability is ready.

    ``kind`` is ``"stt"`` or ``"voices"``. Missing fields are Mac servers and
    mean available; unknown fields are ignored.
    """
    if not isinstance(payload, dict):
        return True
    if kind == "stt":
        if "stt" not in payload:
            return True
        return payload["stt"] == "ready"
    if "voices" not in payload:
        return True
    voices = payload["voices"]
    if not isinstance(voices, dict):
        return False
    return any(state == "ready" for state in voices.values())


def error_code(response: httpx.Response) -> str | None:
    """The ``error`` field of a refusal body, if it has one."""
    try:
        payload = response.json()
    except ValueError:
        return None
    if isinstance(payload, dict):
        value = payload.get("error")
        if isinstance(value, str):
            return value
    return None


async def probe_health(client_factory, base: str, *, fallback: bool, kind: str) -> tuple[bool, str | None]:
    """Ask ``/health`` once, off the event loop, with the reason when unavailable.

    Returns ``(available, reason)``. Unavailable reasons are ``not_set_up`` for
    the internal service that is absent or lacks a model, and the old shapes
    otherwise (``available()`` false, no new reason).
    """
    if fallback and is_not_there(base):
        return False, "not_set_up"
    try:
        async with client_factory() as http:
            r = await http.get(
                health_url(base),
                timeout=httpx.Timeout(2.0, connect=HEALTH_CONNECT_TIMEOUT_S),
            )
    except httpx.HTTPError:
        if fallback:
            remember_not_there(base)
            return False, "not_set_up"
        return False, None
    if r.status_code != 200:
        return False, "not_set_up" if fallback else None
    try:
        payload = r.json()
    except ValueError:
        return True, None
    if health_available(payload, kind):
        return True, None
    return False, "not_set_up"
