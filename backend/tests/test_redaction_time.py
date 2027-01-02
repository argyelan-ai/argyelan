"""Length-scaling checks for every secret pattern's worst input.

Timing is relative: four times the text may not take clearly more than four
times as long. What counts is the processor time of this thread, so a busy
machine that lets it wait does not show, and of several rounds the fastest of
each length: noise only ever adds time.
"""
from __future__ import annotations

import time

import pytest

from app.log_redaction import (
    _PATTERNS,
    _redact_search_segment,
    redact_secrets,
)
from app.services.heads import redact as R


_PEM_BEGIN = "-----BEGIN " "PRIVATE KEY-----"
_PEM_END = "-----END " "PRIVATE KEY-----"


def _repeat_to(unit: str, n: int) -> str:
    return (unit * ((n // len(unit)) + 1))[:n]


def _per_call(fn, text: str, min_seconds: float = 0.006) -> float:
    loops = 0
    total = 0.0
    while total < min_seconds and loops < 200_000:
        start = time.thread_time()
        fn(text)
        elapsed = time.thread_time() - start
        total += elapsed
        loops += 1
        if loops == 1 and elapsed >= min_seconds:
            break
    return total / loops


def _log_sub(index: int):
    pattern, replacement = _PATTERNS[index]
    return lambda text: pattern.sub(replacement, text)


def _mask_text(text: str) -> str:
    return R.mask_text(text)


def _json_worst(n: int) -> str:
    # One opening quote followed by a long keyword-bearing run: the old
    # nested stars backtracked through the run for every keyword hit.
    return '"' + "tokentoken" * max(1, (n - 1) // 10)


_bare_unit = (
    "eyJ" + "a" * 40 + " "
    + "ghp_" + "a" * 19 + " "
    + "sk-" + "a" * 19 + " "
    + "hf_" + "a" * 29 + " "
    + "xoxb-" + "a" * 9 + " "
    + "AIza" + "a" * 34 + " "
    + "tskey-client-" + "a" * 9 + " "
    + "hooks.slack.com/services/" + "a" * 19 + " "
    + "a" * 63 + " "
)

# Each bare-token alternative gets its own worst input: a long run that
# reaches the boundary check or a missing later literal.
_bare_alternatives: list[tuple[str, str]] = [
    ("bare gh token", "ghp_" + "a" * 100 + "é "),
    ("bare github_pat", "github_pat_" + "a" * 100 + "é "),
    ("bare sk token", "sk-" + "a" * 100 + "é "),
    ("bare sk ant", "sk-ant-" + "a" * 100 + "é "),
    ("bare hf token", "hf_" + "a" * 100 + "é "),
    ("bare slack token", "xoxb-" + "a" * 100 + "é "),
    ("bare stripe key", "rk_live_" + "a" * 100 + "é "),
    ("bare aws key", "AKIA" + "A" * 100 + "é "),
    ("bare google key", "AIza" + "a" * 100 + "é "),
    ("bare gitlab token", "glpat-" + "a" * 100 + "é "),
    ("bare npm token", "npm_" + "a" * 100 + "é "),
    ("bare groq token", "gsk_" + "a" * 100 + "é "),
    ("bare xai token", "xai-" + "a" * 100 + "é "),
    ("bare webhook secret", "whsec_" + "a" * 100 + "é "),
    ("bare tailscale key", "tskey-" + "a" * 100 + " "),
    ("bare sendgrid key", "SG." + "a" * 100 + "é "),
    ("bare digitalocean token", "dop_v1_" + "a" * 100 + "é "),
    ("bare age key", "AGE-SECRET-KEY-1" + "A" * 100 + "é "),
    ("bare slack webhook", "hooks.slack.com/services/" + "a" * 100 + "é "),
    ("bare hex64", "a" * 64 + "é "),
]

_worst: list[tuple[str, object, object]] = [
    # log_redaction._PATTERNS (one entry per pattern)
    ("log bot", _log_sub(0), lambda n: "/bot" + "1" * max(0, n - 4)),
    ("log query credential", _log_sub(1), lambda n: "token=" + "a" * max(0, n - 6)),
    ("log bearer", _log_sub(2), lambda n: "Bearer " + "a" * max(0, n - 7)),
    ("log mc session", _log_sub(3), lambda n: _repeat_to("/mc/sessions/" + "a" * 128, n)),
    ("log s token", _log_sub(4), lambda n: _repeat_to("/s/" + "a" * 200, n)),
    ("log deliverable view", _log_sub(5), lambda n: _repeat_to("/deliverable-view/" + "a" * 200, n)),
    ("log dv1", _log_sub(6), lambda n: _repeat_to("dv1." + "a" * 100, n)),
    ("log chat view", _log_sub(7), lambda n: _repeat_to("/chat-view/" + "a" * 200, n)),
    ("log cv1", _log_sub(8), lambda n: _repeat_to("cv1." + "a" * 100, n)),
    ("log search pattern", _log_sub(9), lambda n: _repeat_to("/search?", n)),
    # public log path for the search callback
    ("log search via redact_secrets", redact_secrets, lambda n: _repeat_to("/search?", n)),
    ("search segment callback", _redact_search_segment, lambda n: _repeat_to("/search?", n)),
    # heads/redact.py patterns
    ("bare tokens", lambda t: R._BARE_TOKENS.sub(R.REDACTED, t), lambda n: _repeat_to(_bare_unit, n)),
    *[
        (label, lambda t: R._BARE_TOKENS.sub(R.REDACTED, t),
         lambda n, unit=unit: _repeat_to(unit, n))
        for label, unit in _bare_alternatives
    ],
    ("bare jwt repeated dash", R._redact_bare_tokens, lambda n: _repeat_to("eyJ-", n)),
    ("bare jwt via mask_text", _mask_text, lambda n: _repeat_to("eyJ-", n)),
    # Whole secrets, one after the other: each hit must not look through the
    # rest of the text again (many JWTs and no other token did that).
    ("many whole jwts", _mask_text, lambda n: _repeat_to("eyJa.b.c ", n)),
    ("many whole tokens", _mask_text, lambda n: _repeat_to("hf_" + "a" * 30 + " ", n)),
    ("many whole key blocks", _mask_text, lambda n: _repeat_to(_PEM_BEGIN + "\nAAAA\n" + _PEM_END + "\n", n)),
    ("jwts, then one other token", _mask_text,
     lambda n: _repeat_to("eyJa.b.c ", n - 40) + " hf_" + "a" * 36),
    ("private key begin marker", lambda t: R._PRIVATE_KEY_BEGIN.sub(R.REDACTED, t),
     lambda n: _repeat_to(_PEM_BEGIN, n)),
    ("private key end marker", lambda t: R._PRIVATE_KEY_END.sub(R.REDACTED, t),
     lambda n: _repeat_to(_PEM_END, n)),
    ("private key block scan", R._redact_private_key_blocks,
     lambda n: _repeat_to(_PEM_BEGIN, n)),
    ("private key via mask_text", _mask_text,
     lambda n: _repeat_to(_PEM_BEGIN, n)),
    ("cookie header", lambda t: R._COOKIE_HEADER.sub("X", t),
     lambda n: "Cookie:" + "\n" * max(0, n - 7)),
    ("env style secret", lambda t: R._ENV_STYLE_SECRET.sub("X", t),
     lambda n: _repeat_to("A" * 100 + "TOKEN ", n)),
    ("x-api-key header", lambda t: R._HEADER_SECRET.sub("X", t),
     lambda n: "x-api-key:" + " " * max(0, n - 10)),
    ("authorization scheme", lambda t: R._AUTH_SCHEME_SECRET.sub("X", t),
     lambda n: "Authorization:" + " " * max(0, n - 14)),
    ("cli flag", lambda t: R._CLI_FLAG_SECRET.sub("X", t),
     lambda n: "--token" + " " * max(0, n - 7)),
    ("json key", lambda t: R._JSON_KEY_SECRET.sub("X", t), _json_worst),
    ("json via mask_text", _mask_text, _json_worst),
    ("url userinfo", lambda t: R._URL_USERINFO_SECRET.sub("X", t),
     lambda n: "://user:" + "p" * max(0, n - 8)),
    ("secret key name", lambda t: R._SECRET_KEY_NAME.sub("X", t),
     lambda n: _repeat_to("token", n)),
    ("secret env key", lambda t: R._SECRET_ENV_KEY.sub("X", t),
     lambda n: "x" * max(0, n - 6) + "TOKEN"),
    # Shared forms through the public log entry point (both maskers use the
    # same list): each shape and its near miss must stay linear.
    ("shared gh token log", redact_secrets, lambda n: "ghp_" + "a" * max(0, n - 4)),
    ("shared gh near miss log", redact_secrets, lambda n: _repeat_to("ghp_", n)),
    ("shared sk-ant token log", redact_secrets, lambda n: "sk-ant-" + "a" * max(0, n - 7)),
    ("shared sk near miss log", redact_secrets, lambda n: _repeat_to("sk-", n)),
    ("shared hf token log", redact_secrets, lambda n: "hf_" + "a" * max(0, n - 3)),
    ("shared stripe token log", redact_secrets, lambda n: "rk_live_" + "a" * max(0, n - 8)),
    ("shared aws key log", redact_secrets, lambda n: "AKIA" + "A" * max(0, n - 4)),
    ("shared google key log", redact_secrets, lambda n: "AIza" + "a" * max(0, n - 4)),
    ("shared age key log", redact_secrets, lambda n: "AGE-SECRET-KEY-1" + "A" * max(0, n - 17)),
    ("shared slack webhook log",
     redact_secrets, lambda n: "hooks.slack.com/services/" + "a" * max(0, n - 27)),
    ("shared jwt log", redact_secrets, lambda n: _repeat_to("eyJa.b.c ", n)),
    ("shared jwt dash near miss log", redact_secrets, lambda n: _repeat_to("eyJ-", n)),
    ("shared pem log", redact_secrets, lambda n: _repeat_to(_PEM_BEGIN, n)),
    ("shared pem block log",
     redact_secrets, lambda n: _repeat_to(
         "-----BEGIN " + "PRIVATE KEY-----\n" + "A" * 64 + "\n-----END " + "PRIVATE KEY-----\n", n
     )),
    ("shared url userinfo log", redact_secrets, lambda n: "://user:" + "p" * max(0, n - 10) + "@h"),
    ("shared url no-at near miss log", redact_secrets, lambda n: "://user:" + "p" * max(0, n - 8)),
    ("shared url marker near miss log", redact_secrets, lambda n: _repeat_to("://", n)),
    ("shared cookie log", redact_secrets, lambda n: "Cookie:" + "\n" * max(0, n - 7)),
    ("shared env style log", redact_secrets, lambda n: _repeat_to("A" * 100 + "TOKEN ", n)),
    ("shared x-api-key log", redact_secrets, lambda n: "x-api-key:" + " " * max(0, n - 10)),
    ("shared authorization log", redact_secrets, lambda n: "Authorization:" + " " * max(0, n - 14)),
    ("shared cli flag log", redact_secrets, lambda n: "--token" + " " * max(0, n - 7)),
    ("shared json key log", redact_secrets, _json_worst),
    ("shared password eq log", redact_secrets, lambda n: "password" + " " * max(0, n - 8)),
]

_BASE = 4096
_ROUNDS = 6


@pytest.mark.parametrize("label, run, build", _worst, ids=[w[0] for w in _worst])
def test_pattern_time_grows_at_most_linearly(label, run, build):
    short_text = build(_BASE)
    long_text = build(_BASE * 4)
    # Four times the length: a linear pattern takes ~4x, a quadratic one ~16x.
    # The ceiling lies in the middle, far from both, so neither a cold cache
    # nor a busy machine decides.
    short = long = float("inf")
    for done in range(1, _ROUNDS + 1):
        short = min(short, _per_call(run, short_text))
        long = min(long, _per_call(run, long_text))
        if done >= 2 and long <= 8 * short:
            break
    assert long <= 8 * short, (
        f"{label}: len {len(short_text)} -> {len(long_text)} took "
        f"{short * 1000:.3f} ms -> {long * 1000:.3f} ms "
        f"(ratio {long / short:.2f}x)"
    )


def test_windows_command_forms_are_linear_at_64k():
    secret = "P@55" + "w0rd!"
    repeat = lambda unit, n: (unit * ((n // len(unit)) + 1))[:n]
    builders = [
        ("net user", lambda n: repeat(f"net user alice {secret}\n", n)),
        ("net user prose near miss", lambda n: repeat("the net user count grew\n", n)),
        ("net user switch near miss", lambda n: repeat("net user alice /active:no\n", n)),
        ("ConvertTo-SecureString", lambda n: repeat(
            f"ConvertTo-SecureString '{secret}' -AsPlainText -Force\n", n)),
        ("ConvertTo-SecureString near miss", lambda n: repeat(
            "ConvertTo-SecureString $variable\n", n)),
        ("ConvertTo-SecureString unclosed", lambda n: "ConvertTo-SecureString '" + "a" * max(0, n - 24)),
        ("quotes that lead nowhere", lambda n: repeat("'a", n)),
        ("only single quotes", lambda n: "'" * n),
        ("only double quotes", lambda n: '"' * n),
        ("JSON in a CSV cell", lambda n: repeat('{""id"":""7"",""name"":""x""}', n)),
        ("quotes beside the command", lambda n: "ConvertTo-SecureString $x\n" + "'" * n),
        ("backtick quotes beside the command", lambda n: "ConvertTo-SecureString $x\n" + '"`' * (n // 2)),
        ("cmdkey switches", lambda n: repeat("cmdkey /", n)),
        ("one cmdkey, many switches", lambda n: "cmdkey" + " /a" * (n // 3)),
        ("net user switches", lambda n: "net user" + " /a" * (n // 3)),
        ("ssh and nothing", lambda n: repeat("ssh -a b c ", n)),
        ("doubled quotes", lambda n: "net user alice '" + "''" * (n // 2)),
        ("backticks", lambda n: 'net user alice "' + "`" * n),
        ("many slash c", lambda n: repeat("/c net user ", n)),
        ("cmdkey", lambda n: repeat(f"cmdkey /add:host /user:alice /pass:{secret}\n", n)),
        ("cmdkey near miss", lambda n: repeat("cmdkey /add:host /user:alice\n", n)),
        ("cmdkey unclosed quote", lambda n: "cmdkey /add:host /user:alice /pass:\"" + "a" * max(0, n - 45)),
    ]
    for label, build in builders:
        short_text = build(16384)
        long_text = build(65536)
        short = long = float("inf")
        for done in range(1, _ROUNDS + 1):
            short = min(short, _per_call(_mask_text, short_text))
            long = min(long, _per_call(_mask_text, long_text))
            if done >= 2 and long <= max(0.05, 8 * short):
                break
        assert long < 1.0, f"{label}: {long:.2f} s for one text of {len(long_text)}"
        assert long <= max(0.05, 8 * short), (  # below, the ratio of two tiny times is noise
            f"{label}: len {len(short_text)} -> {len(long_text)} took "
            f"{short * 1000:.3f} ms -> {long * 1000:.3f} ms "
            f"(ratio {long / short:.2f}x)"
        )
