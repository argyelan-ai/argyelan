"""Masking for anything read out of a head run folder before it leaves the
API — head transcripts, ``head.log``, run records (docs/decisions/085
Nachtrag 2026-10-04 §4: the chat view only ever reads files, but a file a
head wrote can contain anything the head's tool calls touched).

Two layers, always both:

1. ``app.secret_forms`` — the ONE shared list of secret forms, also used by
   ``app.log_redaction`` (keys with a prefix, bare JWTs, private key blocks,
   passwords in a URL address, values behind a name, the route tokens and
   search query). ``mask_text`` adds only the mask-only 64-hex length guess
   below.
2. ``head_env_values`` catches secrets by VALUE: whatever the operator (or
   a cloud recipe) put in this run's own ``head.env`` — a provider API key
   that carries no recognisable prefix is invisible to layer 1, but it is
   a short, known string the backend already has on disk for this exact
   run. ``anhang.md`` section D's stichprobe found both kinds in real
   transcripts (a 6-10 char OAuth-token fragment, and a bare key= value).
   Only SECRET-shaped keys (``…_API_KEY``/``…_TOKEN``/``…_SECRET``) feed
   this layer — ``head.env`` also carries ``ANTHROPIC_MODEL``/
   ``ANTHROPIC_BASE_URL`` etc., and those must stay readable (a head's
   model/engine is operationally interesting, not a secret; review finding
   on PR #751 — folding every ≥8-char value in made the model slug
   "<redacted>" for every claude-harness fixture/run).

Never log or return a value found by ``head_env_values`` anywhere except as
input to ``mask_text``/``mask_tree`` — the whole point is that it never
reaches a response body unredacted.
"""
from __future__ import annotations

import re
from typing import Any

from app import secret_forms as _forms
from app.services.heads.files import read_head_file

REDACTED = "<redacted>"

# Aliases kept for the timing tests and other direct readers of this module.
_BARE_TOKENS = _forms.BARE_TOKENS
_PRIVATE_KEY_BEGIN = _forms._PRIVATE_KEY_BEGIN
_PRIVATE_KEY_END = _forms._PRIVATE_KEY_END
_COOKIE_HEADER = _forms._COOKIE_HEADER
_ENV_STYLE_SECRET = _forms._ENV_STYLE_SECRET
_HEADER_SECRET = _forms._HEADER_SECRET
_AUTH_SCHEME_SECRET = _forms._AUTH_SCHEME_SECRET
_CLI_FLAG_SECRET = _forms._CLI_FLAG_SECRET
_JSON_KEY_SECRET = _forms._JSON_KEY_SECRET
_URL_USERINFO_SECRET = _forms._URL_USERINFO_SECRET


def _redact_bare_tokens(text: str) -> str:
    """Bare tokens/JWTs plus the 64-hex length guess (mask-only)."""
    return _forms.HEX64.sub(REDACTED, _forms._redact_bare_tokens(text, REDACTED))


def _redact_private_key_blocks(text: str) -> str:
    return _forms._redact_private_key_blocks(text, REDACTED)


#: A value shorter than this is too common (model slugs, short flags) to
#: redact just for appearing in ``head.env`` — matches the bauplan's "≥ 8
#: Zeichen" rule and avoids masking e.g. a one-word model family name.
_MIN_EXTRA_LEN = 8

#: Which ``head.env`` KEYS carry a secret VALUE worth folding into
#: ``mask_text``'s ``extra`` tuple — ``…_API_KEY``/``…_TOKEN``/``…_SECRET``
#: (mirrors ``HEAD_ENV_KEYS``' naming convention in ``scripts/head/mc-head``
#: and ``services/heads/launcher.py``). Everything else ``head.env`` carries
#: today (``ANTHROPIC_BASE_URL``, ``ANTHROPIC_MODEL``,
#: ``ANTHROPIC_SMALL_FAST_MODEL``, ``OPENAI_BASE_URL``, ``OPENAI_MODEL``) is
#: operational, not secret, and must survive masking.
_SECRET_ENV_KEY = re.compile(r"(API_KEY|TOKEN|SECRET)$", re.IGNORECASE)


def mask_text(text: str, extra: tuple[str, ...] = ()) -> str:
    """Every shared secret form + the 64-hex mask-only guess + every
    ``extra`` value this run's own ``head.env`` carries (longer than a few
    characters)."""
    out = text
    if _forms.may_contain_secret(out):
        out = _forms.apply_forms(out, REDACTED, log_gate=_forms.legacy_log_gate)
    out = _forms.HEX64.sub(REDACTED, out)
    for value in extra:
        if value and len(value) >= _MIN_EXTRA_LEN:
            out = out.replace(value, REDACTED)
    return out


#: A dict KEY whose name alone marks its value as secret, regardless of
#: shape — a structured tool event carries its payload as an actual dict
#: (``detail: {"api_key": "…", "headers": {"Authorization": "Basic …"}}``,
#: an MCP or web tool's input/output can be any key/value pairs), and by
#: the time ``mask_tree`` sees it, the value is already a plain Python
#: string with no ``=``/``:``/quote shape left for ``mask_text``'s TEXT
#: patterns to anchor on — round 3 review finding on PR #751:
#: ``mask_tree({'detail': {'api_key': 'Zq9x…', 'password': 'Zq9x…',
#: 'headers': {'Authorization': 'Basic Zq9x…'}}})`` returned all three
#: values unredacted before this fix. No ``\b`` anchors on purpose: a key
#: like ``input_tokens`` matching the ``token`` fragment is harmless (its
#: value is an ``int``, never checked below), and a false-positive STRING
#: match only means over-redacting, never under-redacting.
_SECRET_KEY_NAME = re.compile(r"(?i)(api[_-]?key|token|secret|password|passwd|authorization|cookie|credential)")


def mask_tree(obj: Any, extra: tuple[str, ...] = ()) -> Any:
    """``mask_text`` recursively over a dict/list/str structure — the shape
    returned by ``transcript_chat.read_history`` (events, nested ``detail``
    dicts, tool results). Non-string leaves (ints, bools, ``None``) pass
    through unchanged; only string content can carry a secret.

    A dict value is checked AGAINST ITS OWN KEY first (``_SECRET_KEY_NAME``)
    before anything else: a secret-shaped key's STRING value is replaced
    wholesale, never handed to ``mask_text``'s shape patterns at all — the
    value of ``"api_key"`` might be an opaque provider token with no
    recognisable shape of its own, exactly the case layer 1 (shape) and the
    old key-blind layer 2 (nested recursion only) both missed."""
    if isinstance(obj, str):
        return mask_text(obj, extra)
    if isinstance(obj, dict):
        out: dict[Any, Any] = {}
        for k, v in obj.items():
            if isinstance(k, str) and isinstance(v, str) and _SECRET_KEY_NAME.search(k):
                out[k] = REDACTED
            else:
                out[k] = mask_tree(v, extra)
        return out
    if isinstance(obj, list):
        return [mask_tree(v, extra) for v in obj]
    return obj


def _unquote(value: str) -> str:
    """Undo exactly what ``services/heads/launcher._format_env`` (the only
    writer of a real ``head.env``) does: wrap a value in single quotes.
    Also accepts double quotes and a leading ``export `` — a human editing
    ``head.env`` by hand on the host might use either; being liberal here
    costs nothing and this value is only ever used to redact itself."""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    return value


def head_env_values(run) -> tuple[str, ...]:
    """The values of this run's own ``head.env`` whose KEY looks like a
    secret (``…_API_KEY``/``…_TOKEN``/``…_SECRET``) — never the keys
    themselves, never a model/URL value.

    Reads the file the same safe way every other head-writable file is read
    (``files.read_head_file``: ``O_NOFOLLOW``, regular files only) — even
    though ``head.env`` is backend-written, not head-written, the same
    symlink defence costs nothing and keeps one code path. Blank lines and
    comments are skipped, an optional ``export `` prefix is dropped, and a
    value wrapped in matching quotes is unwrapped — ``_format_env`` always
    writes ``KEY='value'``, and parsing it any other way (the previous
    version of this function did a bare ``strip()``) means the value this
    function returns is the QUOTED string, which never matches its own
    appearance in a transcript: live check against a real run (fcbf9b5d,
    2026-10-04) found 4/4 head.env values quoted and 0 redactions, every one
    ≥8 chars. A value is only ever RETURNED to be masked away, never
    printed, logged or placed in a response on its own.
    """
    text = read_head_file(run.folder / "head.env", 8_000) or ""
    values: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):]
        key, _, value = line.partition("=")
        key = key.strip()
        value = _unquote(value.strip())
        if value and _SECRET_ENV_KEY.search(key):
            values.append(value)
    return tuple(values)
