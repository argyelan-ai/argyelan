"""The address and health contract of the built-in speech container.

Dictation and reading aloud both fall back to ONE service when the operator
has set no address of their own (``stt_base_url`` / ``tts_base_url``): the
``speech`` container from ``docker/speech``. The fallback lives here, once;
the provider settings stay empty and the channel voice-note chain
(``voice_transcription``) never sees it.

The fallback name can also belong to another device on the network, so before
a recording or a text is sent there the service must prove it is ours: a 200
JSON object with both ``stt`` (a string) and ``voices`` (an object). An
operator address keeps the old Mac rule: a missing field means available.
A name that cannot be resolved is not asked again for a few seconds, and a
positive identity check is remembered no longer than that.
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
#: How long a fallback that proved to be our service is remembered.
OURS_TTL_S = 3.0
#: Keyed by internal base URL, value is the monotonic time it expires.
_not_there: dict[str, float] = {}
_ours: dict[str, float] = {}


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
    """For tests: forget remembered lookup failures and positive checks."""
    _not_there.clear()
    _ours.clear()


def _remembered(cache: dict[str, float], base: str) -> bool:
    until = cache.get(base)
    if until is None:
        return False
    if _now() < until:
        return True
    cache.pop(base, None)
    return False


def is_not_there(base: str) -> bool:
    return _remembered(_not_there, base)


def remember_not_there(base: str) -> None:
    _not_there[base] = _now() + NOT_THERE_TTL_S
    _ours.pop(base, None)


def is_ours(base: str) -> bool:
    return _remembered(_ours, base)


def remember_ours(base: str) -> None:
    _ours[base] = _now() + OURS_TTL_S
    _not_there.pop(base, None)


def is_our_service(payload: object) -> bool:
    """Both fields of the built-in container, with their JSON types."""
    return (
        isinstance(payload, dict)
        and isinstance(payload.get("stt"), str)
        and isinstance(payload.get("voices"), dict)
    )


def health_available(payload: object, kind: str, *, fallback: bool = False) -> bool:
    """Whether a 200 health payload says the asked capability is ready.

    ``kind`` is ``"stt"`` or ``"voices"``. For the fallback both new fields
    must exist (our container); for an operator address missing fields are
    Mac servers and mean available. Unknown fields are ignored.
    """
    if not isinstance(payload, dict):
        return False if fallback else True
    if fallback and not is_our_service(payload):
        return False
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


async def verify_our_service(client_factory, base: str) -> tuple[bool, str | None]:
    """Ask the fallback's ``/health`` before a recording or text is sent.

    It counts as ours only when it answers 200 with a JSON object holding both
    ``stt`` (a string) and ``voices`` (an object). Returns ``(ok, reason)``;
    the positive answer is remembered briefly so a replaced container is asked
    again within the ``not there`` lifetime.
    """
    if is_not_there(base):
        return False, "not_set_up"
    if is_ours(base):
        return True, None
    try:
        async with client_factory() as http:
            r = await http.get(
                health_url(base),
                timeout=httpx.Timeout(2.0, connect=HEALTH_CONNECT_TIMEOUT_S),
                follow_redirects=False,
            )
    except (httpx.ConnectError, httpx.ConnectTimeout):
        remember_not_there(base)
        return False, "not_set_up"
    except httpx.HTTPError:
        return False, "service_off"
    if r.status_code != 200:
        return False, "not_set_up"
    try:
        payload = r.json()
    except ValueError:
        return False, "not_set_up"
    if not is_our_service(payload):
        return False, "not_set_up"
    remember_ours(base)
    return True, None


async def probe_health(client_factory, base: str, *, fallback: bool, kind: str) -> tuple[bool, str | None]:
    """Ask ``/health`` once, off the event loop, with the reason when unavailable.

    Returns ``(available, reason)``. Unavailable reasons are ``not_set_up`` for
    the internal service that is absent or lacks a model, ``service_off`` when
    it is there and breaks off, and the old shapes otherwise.
    """
    if fallback and is_not_there(base):
        return False, "not_set_up"
    try:
        async with client_factory() as http:
            r = await http.get(
                health_url(base),
                timeout=httpx.Timeout(2.0, connect=HEALTH_CONNECT_TIMEOUT_S),
                follow_redirects=False,
            )
    except (httpx.ConnectError, httpx.ConnectTimeout):
        if fallback:
            remember_not_there(base)
            return False, "not_set_up"
        return False, None
    except httpx.HTTPError:
        if fallback:
            return False, "service_off"
        return False, None
    if r.status_code != 200:
        return False, "not_set_up" if fallback else None
    try:
        payload = r.json()
    except ValueError:
        return (False, "not_set_up") if fallback else (True, None)
    if fallback and is_our_service(payload):
        remember_ours(base)
    if health_available(payload, kind, fallback=fallback):
        return True, None
    return False, "not_set_up"
