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

from app import secret_forms as _forms

REDACTED = "<REDACTED>"

# Re-exports used by the timing and equivalence tests.
_PATTERNS = _forms._LOG_PATTERNS
_redact_search_segment = _forms._redact_search_segment


def redact_secrets(text: str) -> str:
    """Replace known secret patterns in `text`. Idempotent: the placeholder
    contains `<`/`>` and is not matched again by any pattern."""
    if not _forms.may_contain_secret(text):
        return text
    return _forms.apply_forms(text, REDACTED, log_gate=_forms.legacy_log_gate)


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
        # uvicorn's AccessFormatter unpacks exactly five fields. Keep that
        # shape and still clean a secret cut across the request-line fields.
        if (
            record.name == "uvicorn.access"
            and isinstance(record.args, tuple)
            and len(record.args) == 5
        ):
            args = list(record.args)
            request_line = f"{args[1]} {args[2]} HTTP/{args[3]}"
            cleaned_line = redact_secrets(request_line)
            if cleaned_line != request_line:
                body, sep, version = cleaned_line.rpartition(" HTTP/")
                if sep:
                    method, _, path = body.partition(" ")
                    args[1], args[2], args[3] = method, path, version
            for index, value in enumerate(args):
                if isinstance(value, str):
                    args[index] = redact_secrets(value)
            record.args = tuple(args)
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
