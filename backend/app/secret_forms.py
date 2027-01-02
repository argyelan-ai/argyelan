"""One list of secret forms for log redaction and transcript masking.

Standard library only: ``app.log_redaction`` is imported very early and by
other processes, so this module imports nothing from the app (no settings,
no database, no models).

Each form takes the text and the caller's marker. Log-only forms keep their
historical marker ``<REDACTED>`` — also when mask_text runs them — so every
already-masked line stays byte-identical. Shape forms take the caller's
marker: ``<REDACTED>`` in logs, ``<redacted>`` in head transcripts.
"""
from __future__ import annotations

import re
from collections.abc import Callable

# Historical marker of the log-side forms (also used by mask_text before
# the forms were shared).
LOG_MARKER = "<REDACTED>"


# ── Web search query segment (linear callback) ────────────────────────────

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
            out.append(LOG_MARKER)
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
            out.append(LOG_MARKER)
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


# ── Log-side forms (historical marker <REDACTED>) ─────────────────────────

_LOG_PATTERNS: tuple[tuple[re.Pattern[str], str | Callable[[re.Match[str]], str]], ...] = (
    # Telegram bot token in the path: /bot<id>:<secret>/method — redact the ID
    # too, it identifies the bot uniquely.
    (re.compile(r"/bot\d+:[A-Za-z0-9_-]+"), f"/bot{LOG_MARKER}"),
    # Credential query parameters. The value ends at the next &, whitespace or
    # quote — other parameters stay readable.
    (
        re.compile(
            r"\b(token|ticket|access_token|refresh_token|api_key|apikey|key|secret|password)"
            r"=[^&\s\"'<]+",
            re.IGNORECASE,
        ),
        rf"\1={LOG_MARKER}",
    ),
    # Authorization header, in case a library logs its headers.
    (re.compile(r"\bBearer\s+[A-Za-z0-9._\-]+"), f"Bearer {LOG_MARKER}"),
    # Browser-session tokens (ADR-088): a session's credential sits in the
    # gateway URL MC calls (`/mc/sessions/<token>`, logged by httpx) and in
    # the address a harness uses (`/s/<token>/`).
    (re.compile(r"(/mc/sessions/)[A-Za-z0-9_-]{32,128}"), rf"\1{LOG_MARKER}"),
    (re.compile(r"(/s/)[A-Za-z0-9_-]{32,128}(?![A-Za-z0-9_-])"), rf"\1{LOG_MARKER}"),
    # HTML preview folder view (routers/deliverable_view.py): the sandboxed
    # frame cannot send a header, so its signed token is the path segment
    # after /deliverable-view/ — uvicorn's access log writes it.
    (re.compile(r"(/deliverable-view/)[^/\s?#\"'<>]+"), rf"\1{LOG_MARKER}"),
    # ... and the token by its own shape (dv1.<claims>.<signature>, both
    # base64url), wherever it stands — percent-encoded inside another URL's
    # query (after "%2F", so no word boundary), or on its own.
    (re.compile(r"dv1\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}"), LOG_MARKER),
    # The same for a chat's result page (routers/chat_result_view.py):
    # /chat-view/<cv1 token>/<file>.
    (re.compile(r"(/chat-view/)[^/\s?#\"'<>]+"), rf"\1{LOG_MARKER}"),
    (re.compile(r"cv1\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}"), LOG_MARKER),
    # Web search (routers/search.py): what an agent searches for is private
    # and stays out of the logs — MC's own route (`/api/v1/search?q=`, in
    # uvicorn's access log) and the engine call (`/search?q=…&format=json`,
    # logged by httpx). Only the q value goes; lang / n / format stay.
    (_SEARCH_SEGMENT, _redact_search_match),
)

_LOG_FORM_NAMES = (
    "telegram_bot",
    "credential_query",
    "bearer_header",
    "mc_session_path",
    "s_session_path",
    "deliverable_view_path",
    "deliverable_view_token",
    "chat_view_path",
    "chat_view_token",
    "search_query",
)


# ── Prefixed keys and bare JWTs (linear) ──────────────────────────────────

#: Tokens that appear BARE in a harness transcript (no ``key=``/``Bearer``
#: prefix to anchor on). The ``[A-Fa-f0-9]{64}`` length guess stays in
#: ``heads.redact``: logs carry many ids and digests of that length and must
#: stay readable.
BARE_TOKENS = re.compile(
    r"\b(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,}|sk-ant-[A-Za-z0-9_-]{20,}"
    r"|hf_[A-Za-z0-9]{30,}"
    # Slack, Stripe-style, AWS access key id, Google API key, GitLab, npm tokens.
    r"|xox[abprs]-[A-Za-z0-9-]{10,}|[rsp]k_(?:live|test)_[A-Za-z0-9]{16,}|(?:AKIA|ASIA)[0-9A-Z]{16}"
    r"|AIza[0-9A-Za-z_-]{35}|glpat-[A-Za-z0-9_-]{20,}|npm_[A-Za-z0-9]{36}"
    # Groq, xAI, Stripe webhook, Tailscale, SendGrid, DigitalOcean, age keys.
    r"|gsk_[A-Za-z0-9]{20,}|xai-[A-Za-z0-9]{20,}|whsec_[A-Za-z0-9+/=]{16,}|tskey-[a-z]+-[A-Za-z0-9-]{10,}"
    r"|SG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}|do[pro]_v1_[a-f0-9]{32,}|AGE-SECRET-KEY-1[0-9A-Z]{20,})\b"
    # A Slack incoming-webhook URL carries its secret in the path.
    r"|hooks\.slack\.com/services/[A-Za-z0-9/]{20,}"
)

#: The mask-only length guess, kept out of the shared list: a 40-character
#: git commit stays readable, and logs carrying 64-hex ids/digests must not
#: be masked by shape alone. Head transcripts still mask it (existing rule).
HEX64 = re.compile(r"(?<![\w:])[A-Fa-f0-9]{64}(?![\w])")


def _is_word_char(ch: str) -> bool:
    return ch == "_" or ch.isalnum()


def _is_run_char(ch: str) -> bool:
    return ch == "-" or _is_word_char(ch)


def _jwt_matches(text: str) -> list[tuple[int, int]]:
    """All ``\\beyJ[\\w-]+\\.[\\w-]+\\.[\\w-]+\\b`` matches, in order.

    Tokenising into maximal ``[\\w-]`` runs (with their dot chains) once
    avoids rescanning the rest of a run from every ``eyJ`` start; the old
    bare-token regex did that and was quadratic on repeated ``eyJ-``.
    """
    if "eyJ" not in text:
        return []
    length = len(text)
    runs: list[tuple[int, int, bool, int]] = []
    at = 0
    while at < length:
        if _is_run_char(text[at]):
            start = at
            has_word = False
            last_word_end = -1
            while at < length and _is_run_char(text[at]):
                if _is_word_char(text[at]):
                    has_word = True
                    last_word_end = at + 1
                at += 1
            runs.append((start, at, has_word, last_word_end))
        else:
            at += 1
    matches: list[tuple[int, int]] = []
    run_count = len(runs)
    for index, (start, end, _has_word, _last_word_end) in enumerate(runs):
        if end >= length or text[end] != ".":
            continue
        if index + 1 >= run_count or runs[index + 1][0] != end + 1:
            continue
        second_end = runs[index + 1][1]
        if second_end >= length or text[second_end] != ".":
            continue
        if index + 2 >= run_count or runs[index + 2][0] != second_end + 1:
            continue
        _third_start, _third_end, third_has_word, third_last_word_end = runs[index + 2]
        if not third_has_word:
            continue
        match_end = third_last_word_end
        candidate = text.find("eyJ", start, end)
        while candidate != -1:
            if (candidate == 0 or not _is_word_char(text[candidate - 1])) and candidate + 3 < end:
                matches.append((candidate, match_end))
            candidate = text.find("eyJ", candidate + 1, end)
    return matches


def _redact_bare_tokens(text: str, marker: str) -> str:
    """``BARE_TOKENS`` + bare JWTs, leftmost match wins as in one regex."""
    jwt = _jwt_matches(text)
    out: list[str] = []
    last = 0
    pos = 0
    jwt_index = 0
    # Searched again only once the last answer lies behind ``pos``. "None left"
    # stays true as well: asking again after every JWT would be quadratic.
    match = BARE_TOKENS.search(text)
    while True:
        while jwt_index < len(jwt) and jwt[jwt_index][0] < pos:
            jwt_index += 1
        next_jwt = jwt[jwt_index] if jwt_index < len(jwt) else None
        if match is not None and match.start() < pos:
            match = BARE_TOKENS.search(text, pos)
        if next_jwt is None and match is None:
            break
        if next_jwt is not None and (match is None or next_jwt[0] < match.start()):
            start, end = next_jwt
        else:
            start, end = match.start(), match.end()
        out.append(text[last:start])
        out.append(marker)
        last = end
        pos = end
    out.append(text[last:])
    return "".join(out)


# ── Private key blocks (linear marker scan) ───────────────────────────────

#: A PEM private key block — the whole block goes.
#:
#: Markers are matched on their own, then a linear scan links each BEGIN to
#: the first END within 16000 characters (or to the following base64 lines
#: for a cut paste). The old single regex searched up to 16000 chars from
#: every BEGIN start; thousands of cut BEGIN markers made that quadratic.
_PRIVATE_KEY_BEGIN = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----")
_PRIVATE_KEY_END = re.compile(r"-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----")
_BASE64_LINE_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=")


def _redact_private_key_blocks(text: str, marker: str) -> str:
    out: list[str] = []
    last = 0
    scan = 0
    length = len(text)
    end_cached = False
    end_match: re.Match[str] | None = None
    while True:
        begin = _PRIVATE_KEY_BEGIN.search(text, scan)
        if begin is None:
            break
        begin_start = begin.start()
        begin_end = begin.end()
        if not end_cached or (end_match is not None and end_match.start() < begin_end):
            end_match = _PRIVATE_KEY_END.search(text, begin_end)
            end_cached = True
        if end_match is not None and end_match.start() - begin_end <= 16000:
            match_end = end_match.end()
        else:
            pos = begin_end
            while True:
                if text.startswith("\r\n", pos):
                    line_start = pos + 2
                elif text[pos:pos + 1] == "\n":
                    line_start = pos + 1
                else:
                    break
                limit = min(line_start + 100, length)
                k = line_start
                while k < limit and text[k] in _BASE64_LINE_CHARS:
                    k += 1
                if k - line_start < 8:
                    break
                pos = k
            match_end = pos
        out.append(text[last:begin_start])
        out.append(marker)
        last = match_end
        scan = match_end
    out.append(text[last:])
    return "".join(out)


# ── Named-value shapes ────────────────────────────────────────────────────

#: A ``Cookie:`` header line — every cookie value in it.
_COOKIE_HEADER = re.compile(r"(\b(?:Set-)?Cookie:\s*)[^\n]+", re.IGNORECASE)

#: ``SOME_API_KEY=value`` / ``SOME_TOKEN: value`` / ``SOME_SECRET=value`` —
#: an env-style assignment or a debug print of one. Matches the whole
#: identifier, so neither a leading ``_`` nor a lowercase spelling escapes.
_ENV_STYLE_SECRET = re.compile(
    r"\b([A-Z][A-Z0-9_]*)?(API_KEY|SECRET_ACCESS_KEY|TOKEN|SECRET|PASSWORD)(\s*[=:]\s*)\S+",
    re.IGNORECASE,
)

#: An ``x-api-key:`` header line (any case).
_HEADER_SECRET = re.compile(r"\b(x-api-key:\s*)\S+", re.IGNORECASE)

#: ``Authorization: Basic …`` / ``authorization: Token …`` — the other two
#: schemes a debug print of a request might show.
_AUTH_SCHEME_SECRET = re.compile(r"(\bAuthorization:\s*(?:Basic|Token)\s+)\S+", re.IGNORECASE)

#: A secret passed as a CLI flag: ``--api-key xxx``, ``--token=xxx``.
_CLI_FLAG_SECRET = re.compile(r"(--(?:api[_-]?key|token|secret|password)[=\s]+)\S+", re.IGNORECASE)

#: A JSON- or Python-dict-quoted secret-shaped key: ``"OPENAI_API_KEY":
#: "value"``, ``{"apiKey":"value"}`` or ``{'api_key': 'value'}``.
#: The key's quote char is captured once and backreferenced for the key's
#: closing quote and the value's quotes, so single- and double-quoted
#: bodies keep their own style.
_JSON_KEY_SECRET = re.compile(
    r"(?P<prefix>(?P<q>[\"'])(?:"
    r"(?=[A-Za-z_]*?(?:api_?key|token|secret|password))[A-Za-z_]*+"
    r"|[A-Za-z_]*api-key[A-Za-z_]*+"
    r")(?P=q)\s*:\s*(?P=q))"
    r"[^\"']*+"
    r"(?P<suffix>(?P=q))",
    re.IGNORECASE,
)

#: HTTP Basic-auth-style userinfo embedded in a URL — ``scheme://user:pass@
#: host``. Only the password half is replaced; the username stays. The
#: password excludes ``/`` so a path with ``@`` (``/@vite/client``) is not
#: taken for a credential; the authority ends at the first ``/``.
_URL_USERINFO_SECRET = re.compile(r"(://[^/\s:@]+:)[^/@\s]+(@)")

#: A quoted value of PowerShell or cmd. A quote inside is written twice, or
#: behind a backtick in double quotes; without that its rest stayed readable.
#: ``\"…\"`` is the same inside a JSON string or a quoted ``-Command``. Every
#: repeat here and below has an end: from each start of a long line without a
#: match it is read again, and without an end that was quadratic.
_QUOTED = (
    r"(?:\\\"(?P<eq>(?:[^\"\\\r\n]|\\[^\"\r\n]){1,256}+)\\\""
    r"|\"(?P<dq>(?:[^\"\r\n`]|`.|\"\"){1,256}+)\""
    r"|'(?P<sq>(?:[^'\r\n]|''){1,256}+)')"
)
_QUOTED_WORD = r"\\?\"[^\"\r\n]{1,128}\"|'[^'\r\n]{1,128}'"
#: ``/add``, ``/user:"pc\alice"``
_SWITCH = rf"(?:[ \t]+/(?:{_QUOTED_WORD}|[^\s;|&<>()\"']){{1,128}}+)"

#: Windows ``net user <account> <password>``. Only at a command position (also
#: behind ``cmd /c``, ``-Command``, ``--``, ``sudo``, ``powershell``, ``ssh <host>``
#: and ``psexec <host>``), so an ordinary sentence ("the net user count grew")
#: stays readable. Switches (`/add`, `/active:no`, …) may stand before the
#: account, between account and password, or after it (left untouched). ``*``
#: asks for a password and is not one.
_NET_USER_PASSWORD = re.compile(
    r"(?i)(?P<start>^|[\r\n;|&>(){}`$#:\"'\\\[]"
    r"|(?<!\S)(?:/[ck]|--|-c(?:ommand)?|sudo|powershell(?:\.exe)?|pwsh"
    r"|(?:ssh|psexec(?:\.exe)?)(?:[ \t]+-\S{1,128}+(?:[ \t]+[^\s-]\S{0,127}+)?){0,6}[ \t]+\S{1,128}+)(?=[ \t]))"
    r"(?P<prefix>[ \t]*(?:net|net\.exe|net1(?:\.exe)?)[ \t]+user\b"
    rf"{_SWITCH}{{0,12}}[ \t]+(?!/)(?:{_QUOTED_WORD}|[^\s;|&<>()\"'`]){{1,128}}+{_SWITCH}{{0,12}}[ \t]+)"
    rf"(?:{_QUOTED}|(?P<plain>[^\s;/|&<>()\"'][^\s;|&<>]*))"
)

#: ``ConvertTo-SecureString '<text>'``, also with double quotes or none, with
#: ``-String``, ``-AsPlainText`` and ``-Force`` in any order and any case. A
#: variable or an expression (``ConvertTo-SecureString $variable``) stays.
_CONVERT_TO_SECURE_STRING = re.compile(
    r"(?i)(?P<prefix>\bConvertTo-SecureString\b"
    r"(?:[ \t]+-(?:String|AsPlainText|Force)\b(?::\$true)?){0,6}[ \t:]+\(?)"
    rf"(?:{_QUOTED}|(?<!\()(?P<plain>[^\s;|&<>()\"'$@\\`-][^\s;|&<>()]*))"
)

#: The text piped in: ``'<text>' | ConvertTo-SecureString -AsPlainText``.
_PIPED_SECURE_STRING = re.compile(
    rf"(?i)(?P<prefix>){_QUOTED}(?=[ \t]*\|[ \t]*ConvertTo-SecureString\b)"
)

#: ``cmdkey … /pass:<text>`` (also ``/p:``), quoted or unquoted; only the
#: secret goes, the switches and the quotes stay. ``/password:`` and
#: ``/compass:`` are not ``/pass:``.
_CMDKEY_PASSWORD = re.compile(
    rf"(?i)(?P<prefix>\bcmdkey(?:\.exe)?\b{_SWITCH}{{0,12}}?[ \t]+/(?:pass|p):)"
    rf"(?:{_QUOTED}|(?P<plain>[^\s;|&<>\"'][^\s;|&<>]*))"
)


def _hide_windows(m: re.Match[str], marker: str) -> str:
    """The command and the quotes stay, the value goes."""
    found = m.groupdict()
    head = (found.get("start") or "") + found["prefix"]
    for name, quote in (("eq", '\\"'), ("dq", '"'), ("sq", "'")):
        if found[name] is not None:
            return f"{head}{quote}{marker}{quote}"
    return m.group(0) if found["plain"] == "*" else f"{head}{marker}"


def _form_private_keys(text: str, marker: str) -> str:
    return _redact_private_key_blocks(text, marker)


def _form_bare_tokens(text: str, marker: str) -> str:
    return _redact_bare_tokens(text, marker)


def _form_cookie(text: str, marker: str) -> str:
    return _COOKIE_HEADER.sub(lambda m: f"{m.group(1)}{marker}", text)


def _form_env_style(text: str, marker: str) -> str:
    def replace(m: re.Match[str]) -> str:
        if marker == LOG_MARKER:
            value = m.group(0)[m.end(3) - m.start():]
            if value.startswith(LOG_MARKER):
                # Keep the rest of a query/assignment line already cleaned
                # by the log-side form (``token=<REDACTED>&since=42``).
                return m.group(0)
            amp = value.find("&")
            if amp != -1:
                return (
                    f"{m.group(1) or ''}{m.group(2)}{m.group(3)}{marker}{value[amp:]}"
                )
        return f"{m.group(1) or ''}{m.group(2)}{m.group(3)}{marker}"

    return _ENV_STYLE_SECRET.sub(replace, text)


def _form_header(text: str, marker: str) -> str:
    return _HEADER_SECRET.sub(lambda m: f"{m.group(1)}{marker}", text)


def _form_auth_scheme(text: str, marker: str) -> str:
    return _AUTH_SCHEME_SECRET.sub(lambda m: f"{m.group(1)}{marker}", text)


def _form_cli_flag(text: str, marker: str) -> str:
    return _CLI_FLAG_SECRET.sub(lambda m: f"{m.group(1)}{marker}", text)


def _form_json_key(text: str, marker: str) -> str:
    return _JSON_KEY_SECRET.sub(
        lambda m: f"{m.group('prefix')}{marker}{m.group('suffix')}", text
    )


def _form_url_userinfo(text: str, marker: str) -> str:
    return _URL_USERINFO_SECRET.sub(
        lambda m: f"{m.group(1)}{marker}{m.group(2)}", text
    )


def _form_net_user(text: str, marker: str) -> str:
    return _NET_USER_PASSWORD.sub(lambda m: _hide_windows(m, marker), text)


def _form_convert_secure_string(text: str, marker: str) -> str:
    # The piped form can begin at any quote, so it may not run over every text.
    if "convertto-securestring" not in text.casefold():
        return text
    for pattern in (_CONVERT_TO_SECURE_STRING, _PIPED_SECURE_STRING):
        text = pattern.sub(lambda m: _hide_windows(m, marker), text)
    return text


def _form_cmdkey(text: str, marker: str) -> str:
    return _CMDKEY_PASSWORD.sub(lambda m: _hide_windows(m, marker), text)


def _make_log_form(
    pattern: re.Pattern[str],
    replacement: str | Callable[[re.Match[str]], str],
) -> Callable[[str, str], str]:
    def form(text: str, _marker: str) -> str:
        return pattern.sub(replacement, text)

    return form


#: THE list of forms. Both ``redact_secrets`` (logs) and ``mask_text``
#: (head transcripts) run exactly this order. Log-side forms keep
#: ``<REDACTED>``; all other forms use the caller's marker.
FORMS: tuple[tuple[str, Callable[[str, str], str]], ...] = (
    ("private_key_blocks", _form_private_keys),
    *[
        (f"log_{name}", _make_log_form(pattern, replacement))
        for name, (pattern, replacement) in zip(_LOG_FORM_NAMES, _LOG_PATTERNS)
    ],
    ("bare_tokens_and_jwts", _form_bare_tokens),
    ("cookie_header", _form_cookie),
    ("env_style_secret", _form_env_style),
    ("x_api_key_header", _form_header),
    ("auth_scheme_secret", _form_auth_scheme),
    ("cli_flag_secret", _form_cli_flag),
    ("json_key_secret", _form_json_key),
    ("url_userinfo_secret", _form_url_userinfo),
    ("net_user_password", _form_net_user),
    ("convert_to_secure_string", _form_convert_secure_string),
    ("cmdkey_password", _form_cmdkey),
)


#: The log-side pre-check exactly as mask_text used it through
#: ``redact_secrets`` (case-sensitive). Kept so mask_text stays byte-for-byte
#: identical on its existing corpus; new forms are gated by their own markers.
LEGACY_LOG_MARKERS = (
    "/bot", "token", "ticket", "Bearer", "key=", "apikey", "secret", "/mc/sessions/", "/s/",
    "/deliverable-view/", "dv1.", "/chat-view/", "cv1.", "search?",
)

#: Cheap pre-check markers for the forms the old log masker did not know
#: (lowercase, checked against ``text.casefold()``: the patterns
#: ignore case the same way, a long s counts as an s). Old log markers are checked
#: case-sensitively above first, so uppercase ``KEY=`` keeps its old result.
_NEW_MARKERS = (
    "-----begin ", "ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_",
    "sk-", "hf_", "xox", "_live_", "_test_", "akia", "asia", "aiza",
    "glpat-", "npm_", "gsk_", "xai-", "whsec_", "tskey-", "sg.", "_v1_",
    "age-secret-key-1", "hooks.slack.com/services/", "eyj",
    "token", "secret", "password", "api_key", "api-key", "apikey",
    "cookie:", "authorization:",
    "net ", "net\t", "net.exe", "net1", "convertto-securestring", "cmdkey",
)


def legacy_log_gate(text: str) -> bool:
    return any(marker in text for marker in LEGACY_LOG_MARKERS)


def may_contain_secret(text: str) -> bool:
    """True when any form's cheap pre-check marker can be in `text`.

    For the log only, where it runs for every line. A form that can match
    without one of these markers would leak: ``test_redaction_shared`` holds
    the two together."""
    if any(marker in text for marker in LEGACY_LOG_MARKERS):
        return True
    if "://" in text and "@" in text:
        return True
    low = text.casefold()
    return any(marker in low for marker in _NEW_MARKERS)


def apply_forms(
    text: str,
    marker: str,
    log_gate: Callable[[str], bool] | None = None,
) -> str:
    """Apply THE shared form list with `marker` for caller-marked forms.

    ``log_gate``, when given, is consulted once at the first log-side form
    (after private-key blocks, as in the old mask_text pipeline) and decides
    whether the log-side forms run at all.
    """
    log_enabled = True
    log_decided = log_gate is None
    for name, form in FORMS:
        if not log_decided and name.startswith("log_"):
            log_enabled = bool(log_gate(text))
            log_decided = True
        if log_gate is not None and name.startswith("log_") and not log_enabled:
            continue
        text = form(text, marker)
    return text
