"""Redact secrets from log records before they reach any handler.

Live finding 26.07.2026: in 6 hours the backend logs held 2723 lines with
the full Telegram bot token, because `httpx` logs every outgoing request URL
at INFO (`api.telegram.org/bot<TOKEN>/getUpdates`). Plus JWTs from
`?token=…` query params that `uvicorn.access` writes along — SSE/EventSource
and WebSocket cannot set Authorization headers, so the token MUST go into
the URL.

Both loggers are valuable (request tracing) and stay on; only the secrets
are replaced. The filter hangs on root AND on every logger with its own
handler or disabled propagation (see ``install_log_redaction``) — root
alone is proven not to be enough: uvicorn gives ``uvicorn.access`` its own
handler with ``propagate=False``, whose records never reach the root
handlers.

Important: the filter works on the RENDERED message (`getMessage()`), not
on `record.msg` — uvicorn formats its access lines via %-args, whose
secrets would otherwise slip past the filter.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Callable

REDACTED = "<REDACTED>"


def _redact_search_segment(segment: str) -> str:
    """Linear equivalent of ``(/search\\?(?:[^\\s\"'<>#]*?&)?q=)[^&\\s\"'<>#]*``.

    A segment is already the maximal run without the pattern's boundary
    characters, so no match can cross into it. All ``&q=`` positions are
    found once and consumed left to right with one cursor: no suffix is
    scanned again for every ``/search?`` start (the old lazy lookahead was
    quadratic on repeated starts).
    """
    if "/search?" not in segment:
        return segment
    amp_positions: list[int] = []
    at = segment.find("&q=")
    while at != -1:
        amp_positions.append(at)
        at = segment.find("&q=", at + 1)

    out: list[str] = []
    last = 0
    pos = 0
    amp_idx = 0
    length = len(segment)
    marker = "/search?"
    mark_len = len(marker)
    while True:
        candidate = segment.find(marker, pos)
        if candidate == -1:
            break
        after = candidate + mark_len
        while amp_idx < len(amp_positions) and amp_positions[amp_idx] < after:
            amp_idx += 1
        if amp_idx < len(amp_positions):
            value_start = amp_positions[amp_idx] + 3
            value_end = segment.find("&", value_start)
            if value_end == -1:
                value_end = length
            out.append(segment[last:value_start])
            out.append(REDACTED)
            last = value_end
            pos = value_end
            if value_end >= length:
                break
        elif segment.startswith("q=", after):
            value_start = after + 2
            value_end = segment.find("&", value_start)
            if value_end == -1:
                value_end = length
            out.append(segment[last:value_start])
            out.append(REDACTED)
            last = value_end
            pos = value_end
            if value_end >= length:
                break
        else:
            pos = candidate + 1
    out.append(segment[last:])
    return "".join(out)


# Matches one boundary + one whole segment that contains ``/search?``. The
# callback transforms that segment once, so the regex itself only scans the
# text once even when thousands of ``/search?`` markers have no match.
_SEARCH_SEGMENT = re.compile(r"(^|[\s\"'<>#])([^\s\"'<>#]*?/search\?[^\s\"'<>#]*)")


def _redact_search_match(match: re.Match[str]) -> str:
    return match.group(1) + _redact_search_segment(match.group(2))

# Cheap pre-check: only lines with one of these markers are sent through
# the regex chain at all. Access logs are high-frequency — the vast
# majority hits no marker and then costs only a substring scan.
_MARKERS = (
    "/bot", "token", "ticket", "Bearer", "key=", "apikey", "secret", "/mc/sessions/", "/s/",
    "/deliverable-view/", "dv1.", "/chat-view/", "cv1.", "search?",
)

_PATTERNS: tuple[tuple[re.Pattern[str], str | Callable[[re.Match[str]], str]], ...] = (
    # Telegram bot token in the path: /bot<id>:<secret>/method — redact the ID
    # too, it identifies the bot uniquely.
    (re.compile(r"/bot\d+:[A-Za-z0-9_-]+"), f"/bot{REDACTED}"),
    # Credential query parameters. The value ends at the next &, whitespace or
    # quote — other parameters stay readable.
    (
        re.compile(
            r"\b(token|ticket|access_token|refresh_token|api_key|apikey|key|secret|password)"
            r"=[^&\s\"'<]+",
            re.IGNORECASE,
        ),
        rf"\1={REDACTED}",
    ),
    # Authorization header, in case a library logs its headers.
    (re.compile(r"\bBearer\s+[A-Za-z0-9._\-]+"), f"Bearer {REDACTED}"),
    # Browser-session tokens (ADR-088): a session's credential sits in the
    # gateway URL MC calls (`/mc/sessions/<token>`, logged by httpx) and in
    # the address a harness uses (`/s/<token>/`).
    (re.compile(r"(/mc/sessions/)[A-Za-z0-9_-]{32,128}"), rf"\1{REDACTED}"),
    (re.compile(r"(/s/)[A-Za-z0-9_-]{32,128}(?![A-Za-z0-9_-])"), rf"\1{REDACTED}"),
    # HTML preview folder view (routers/deliverable_view.py): the sandboxed
    # frame cannot send a header, so its signed token is the path segment
    # after /deliverable-view/ — uvicorn's access log writes it. The whole
    # segment goes, whatever it holds (a truncated or tampered token too);
    # the file path after it stays readable.
    (re.compile(r"(/deliverable-view/)[^/\s?#\"'<>]+"), rf"\1{REDACTED}"),
    # ... and the token by its own shape (dv1.<claims>.<signature>, both
    # base64url), wherever it stands — percent-encoded inside another URL's
    # query (after "%2F", so no word boundary), or on its own.
    (re.compile(r"dv1\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}"), REDACTED),
    # The same for a chat's result page (routers/chat_result_view.py):
    # /chat-view/<cv1 token>/<file>.
    (re.compile(r"(/chat-view/)[^/\s?#\"'<>]+"), rf"\1{REDACTED}"),
    (re.compile(r"cv1\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}"), REDACTED),
    # Web search (routers/search.py): what an agent searches for is private
    # and stays out of the logs — MC's own route (`/api/v1/search?q=`, in
    # uvicorn's access log) and the engine call (`/search?q=…&format=json`,
    # logged by httpx). Only the q value goes; lang / n / format stay.
    # The segment pattern + callback is the linear form of the old lazy
    # lookahead; see ``_redact_search_segment``.
    (_SEARCH_SEGMENT, _redact_search_match),
)


def redact_secrets(text: str) -> str:
    """Replace known secret patterns in `text`. Idempotent: the placeholder
    contains `<`/`>` and is not matched again by any pattern."""
    if not any(marker in text for marker in _MARKERS):
        return text
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _redact_arg(value):
    """Clean a single log argument — type-preserving where possible.

    Strings directly. Non-strings via their text form, because that is where
    the most common case hides: httpx logs ``request.url`` as an
    ``httpx.URL`` OBJECT, not as str (`'HTTP Request: %s %s ...', method,
    request.url`). A plain ``isinstance(str)`` test let the Telegram token
    through unfiltered there (live finding 26.07.2026, third attempt).

    Objects without a secret are passed through UNCHANGED — numbers stay
    numbers (``%d``!), foreign types keep their identity.
    """
    if isinstance(value, str):
        return redact_secrets(value)
    try:
        text = str(value)
    except Exception:  # noqa: BLE001 — never let a broken __str__ escalate
        return value
    cleaned = redact_secrets(text)
    return cleaned if cleaned != text else value


def _redact_traceback(record: logging.LogRecord) -> None:
    """An exception names addresses and values too. Every formatter takes the
    text kept in ``exc_text`` when there is one."""
    if record.exc_info and not record.exc_text:
        text = logging.Formatter().formatException(record.exc_info)
    else:
        text = record.exc_text or ""
    cleaned = redact_secrets(text)
    if cleaned != text:
        record.exc_text = cleaned


class SecretRedactingFilter(logging.Filter):
    """Logging filter that removes secrets from the message.

    ALWAYS returns True — a filter that returns False swallows the log line
    completely; we want to keep the line, just without the secret.
    """

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003
        try:
            _redact_traceback(record)
        except Exception:  # noqa: BLE001 — a broken exception never stops the line
            pass
        try:
            original = record.getMessage()
        except Exception:  # noqa: BLE001
            # Python would print the bare arguments to stderr and drop the line.
            try:
                record.msg = f"{redact_secrets(str(record.msg))} [arguments do not fit]"
                record.args = None
            except Exception:  # noqa: BLE001
                pass
            return True

        redacted = redact_secrets(original)
        if redacted == original:
            return True  # nothing to do — most common case, no touching

        # Redact in place: msg AND every arg individually. The %-structure
        # must be kept — uvicorn's AccessFormatter unpacks record.args into
        # exactly five fields, an emptied tuple would make it throw
        # ("--- Logging error ---" instead of the access line, live finding
        # 26.07.2026). Non-strings stay untouched, otherwise %d breaks.
        template = record.msg
        if isinstance(record.args, dict):
            record.args = {k: _redact_arg(v) for k, v in record.args.items()}
        elif isinstance(record.args, tuple):
            record.args = tuple(_redact_arg(a) for a in record.args)
        # The whole line once more, out of cleaned arguments: some secrets show
        # only alone ("env_%s"), some only in the line ("key=%s").
        try:
            finished = redact_secrets(record.getMessage())
        except Exception:  # noqa: BLE001
            finished = redacted
        if isinstance(template, str):
            record.msg = redact_secrets(template)
        if record.name == "uvicorn.access":
            return True
        # Cleaned apart, template and arguments may no longer fit: in "key=%s"
        # the placeholder itself is the value and goes, and the line was lost
        # (live, 01.01.2027). Then the finished line counts.
        try:
            fits = record.getMessage() == finished
        except Exception:  # noqa: BLE001
            fits = False
        if not fits:
            record.msg, record.args = finished, None
        return True


def _attach(target) -> None:
    """Attach the filter to a logger OR handler (idempotent)."""
    if not any(isinstance(f, SecretRedactingFilter) for f in target.filters):
        target.addFilter(SecretRedactingFilter())


def install_log_redaction() -> None:
    """Attach the filter fleet-wide (idempotent, callable several times).

    Two levels, because one alone is proven not to be enough (live finding
    26.07.2026, right after the first deploy: httpx lines were clean,
    uvicorn access lines kept leaking the JWT):

    * **Handler filters** catch everything that arrives at a handler — also
      records propagated up from child loggers (httpx & co.).
    * **Logger filters** are needed for loggers with their OWN handler and
      ``propagate=False`` — exactly how uvicorn configures ``uvicorn.access``.
      Their records never reach the root handlers. A filter on the logger
      itself, by contrast, applies to every record created there.

    The call is idempotent and should run BOTH times: once at import
    (for everything already configured) and once in the lifespan startup
    (for loggers uvicorn creates only at server start).
    """
    root = logging.getLogger()
    _attach(root)
    for handler in root.handlers:
        _attach(handler)

    # All already existing loggers — snapshot via list(), because creating a
    # logger during the iteration can change the dict.
    for name in list(logging.Logger.manager.loggerDict):
        logger = logging.getLogger(name)
        if not isinstance(logger, logging.Logger):  # PlaceHolder entries
            continue
        # Only where needed: own handler (records end there) or disabled
        # propagation (records never reach root).
        if logger.handlers or not logger.propagate:
            _attach(logger)
            for handler in logger.handlers:
                _attach(handler)
