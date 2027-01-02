"""Old-vs-new golden equivalence for every secret shape masked by
``heads.redact.mask_text`` and ``log_redaction.redact_secrets``.

The OLD patterns are frozen here as the reference. The production code must
produce byte-identical output on every generated sample: hiding less is a
leak, hiding more changes readable transcripts. A loosened production pattern
fails on the boundary/minimum-length samples below.
"""
from __future__ import annotations

import random
import re
from typing import Any

from app.log_redaction import redact_secrets
from app.services.heads import redact as R

REDACTED = "<REDACTED>"
R_MARK = "<redacted>"

# ── Frozen OLD log-redaction patterns ─────────────────────────────────────

_OLD_MARKERS = (
    "/bot", "token", "ticket", "Bearer", "key=", "apikey", "secret", "/mc/sessions/", "/s/",
    "/deliverable-view/", "dv1.", "/chat-view/", "cv1.", "search?",
)

_OLD_LOG_PATTERNS = (
    (re.compile(r"/bot\d+:[A-Za-z0-9_-]+"), f"/bot{REDACTED}"),
    (
        re.compile(
            r"\b(token|ticket|access_token|refresh_token|api_key|apikey|key|secret|password)"
            r"=[^&\s\"'<]+",
            re.IGNORECASE,
        ),
        rf"\1={REDACTED}",
    ),
    (re.compile(r"\bBearer\s+[A-Za-z0-9._\-]+"), f"Bearer {REDACTED}"),
    (re.compile(r"(/mc/sessions/)[A-Za-z0-9_-]{32,128}"), rf"\1{REDACTED}"),
    (re.compile(r"(/s/)[A-Za-z0-9_-]{32,128}(?![A-Za-z0-9_-])"), rf"\1{REDACTED}"),
    (re.compile(r"(/deliverable-view/)[^/\s?#\"'<>]+"), rf"\1{REDACTED}"),
    (re.compile(r"dv1\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}"), REDACTED),
    (re.compile(r"(/chat-view/)[^/\s?#\"'<>]+"), rf"\1{REDACTED}"),
    (re.compile(r"cv1\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}"), REDACTED),
    (re.compile(r"(/search\?(?:[^\s\"'<>#]*?&)?q=)[^&\s\"'<>#]*"), rf"\1{REDACTED}"),
)

# ── Frozen OLD heads/redact.py patterns ───────────────────────────────────

_OLD_BARE_TOKENS = re.compile(
    r"\b(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,}|sk-ant-[A-Za-z0-9_-]{20,}"
    r"|hf_[A-Za-z0-9]{30,}|eyJ[\w-]+\.[\w-]+\.[\w-]+"
    r"|xox[abprs]-[A-Za-z0-9-]{10,}|[rsp]k_(?:live|test)_[A-Za-z0-9]{16,}|(?:AKIA|ASIA)[0-9A-Z]{16}"
    r"|AIza[0-9A-Za-z_-]{35}|glpat-[A-Za-z0-9_-]{20,}|npm_[A-Za-z0-9]{36}"
    r"|gsk_[A-Za-z0-9]{20,}|xai-[A-Za-z0-9]{20,}|whsec_[A-Za-z0-9+/=]{16,}|tskey-[a-z]+-[A-Za-z0-9-]{10,}"
    r"|SG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}|do[pro]_v1_[a-f0-9]{32,}|AGE-SECRET-KEY-1[0-9A-Z]{20,})\b"
    r"|hooks\.slack\.com/services/[A-Za-z0-9/]{20,}"
    r"|(?<![\w:])[A-Fa-f0-9]{64}(?![\w])"
)

_OLD_PRIVATE_KEY_BLOCK = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----"
    r"(?:.{0,16000}?-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|(?:\r?\n[A-Za-z0-9+/=]{8,100})*)",
    re.DOTALL,
)

_OLD_COOKIE_HEADER = re.compile(r"(\b(?:Set-)?Cookie:\s*)[^\n]+", re.IGNORECASE)

_OLD_ENV_STYLE_SECRET = re.compile(
    r"\b([A-Z][A-Z0-9_]*)?(API_KEY|SECRET_ACCESS_KEY|TOKEN|SECRET|PASSWORD)(\s*[=:]\s*)\S+",
    re.IGNORECASE,
)

_OLD_HEADER_SECRET = re.compile(r"\b(x-api-key:\s*)\S+", re.IGNORECASE)

_OLD_AUTH_SCHEME_SECRET = re.compile(r"(\bAuthorization:\s*(?:Basic|Token)\s+)\S+", re.IGNORECASE)

_OLD_CLI_FLAG_SECRET = re.compile(r"(--(?:api[_-]?key|token|secret|password)[=\s]+)\S+", re.IGNORECASE)

_OLD_JSON_KEY_SECRET = re.compile(
    r"(?P<prefix>(?P<q>[\"'])(?:[A-Za-z_]*(?:api[_-]?key|token|secret|password)[A-Za-z_]*)(?P=q)\s*:\s*(?P=q))"
    r"[^\"']*"
    r"(?P<suffix>(?P=q))",
    re.IGNORECASE,
)

_OLD_PASSWORD_EQ = re.compile(r"\b(password\s*=\s*)\S+", re.IGNORECASE)

_OLD_URL_USERINFO_SECRET = re.compile(r"(://[^/\s:@]+:)[^/@\s]+(@)")

_OLD_SECRET_KEY_NAME = re.compile(
    r"(?i)(api[_-]?key|token|secret|password|passwd|authorization|cookie|credential)"
)

_OLD_SECRET_ENV_KEY = re.compile(r"(API_KEY|TOKEN|SECRET)$", re.IGNORECASE)


def old_redact_secrets(text: str) -> str:
    if not any(marker in text for marker in _OLD_MARKERS):
        return text
    for pattern, replacement in _OLD_LOG_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def old_mask_text(text: str, extra: tuple[str, ...] = ()) -> str:
    out = _OLD_BARE_TOKENS.sub(R_MARK, old_redact_secrets(_OLD_PRIVATE_KEY_BLOCK.sub(R_MARK, text)))
    out = _OLD_COOKIE_HEADER.sub(lambda m: f"{m.group(1)}{R_MARK}", out)
    out = _OLD_ENV_STYLE_SECRET.sub(
        lambda m: f"{m.group(1) or ''}{m.group(2)}{m.group(3)}{R_MARK}", out
    )
    out = _OLD_HEADER_SECRET.sub(lambda m: f"{m.group(1)}{R_MARK}", out)
    out = _OLD_AUTH_SCHEME_SECRET.sub(lambda m: f"{m.group(1)}{R_MARK}", out)
    out = _OLD_CLI_FLAG_SECRET.sub(lambda m: f"{m.group(1)}{R_MARK}", out)
    out = _OLD_JSON_KEY_SECRET.sub(
        lambda m: f"{m.group('prefix')}{R_MARK}{m.group('suffix')}", out
    )
    out = _OLD_PASSWORD_EQ.sub(lambda m: f"{m.group(1)}{R_MARK}", out)
    out = _OLD_URL_USERINFO_SECRET.sub(lambda m: f"{m.group(1)}{R_MARK}{m.group(2)}", out)
    for value in extra:
        if value and len(value) >= 8:
            out = out.replace(value, R_MARK)
    return out


def old_mask_tree(obj: Any, extra: tuple[str, ...] = ()) -> Any:
    if isinstance(obj, str):
        return old_mask_text(obj, extra)
    if isinstance(obj, dict):
        out: dict[Any, Any] = {}
        for k, v in obj.items():
            if isinstance(k, str) and isinstance(v, str) and _OLD_SECRET_KEY_NAME.search(k):
                out[k] = R_MARK
            else:
                out[k] = old_mask_tree(v, extra)
        return out
    if isinstance(obj, list):
        return [old_mask_tree(v, extra) for v in obj]
    return obj


# ── Corpus ────────────────────────────────────────────────────────────────

# Made-up headers are split so a secret scanner does not take them for a key.
_PEM_BEGIN = "-----BEGIN " "PRIVATE KEY-----"
_PEM_END = "-----END " "PRIVATE KEY-----"
_PEM_BEGIN_RSA = "-----BEGIN RSA " "PRIVATE KEY-----"
_PEM_END_RSA = "-----END RSA " "PRIVATE KEY-----"
_PEM_BEGIN_BLOCK = "-----BEGIN " "PRIVATE KEY BLOCK-----"
_PEM_END_BLOCK = "-----END " "PRIVATE KEY BLOCK-----"
_PEM_BEGIN_OPENSSH = "-----BEGIN OPENSSH " "PRIVATE KEY-----"
_PEM_BEGIN_ENCRYPTED = "-----BEGIN ENCRYPTED " "PRIVATE KEY-----"


def _secrets() -> list[str]:
    """Every shape the existing tests know, at and just around its bounds."""
    out: list[str] = [
        # log redaction shapes
        "/bot123456789:ABCdef_ghi-123/sendMessage",
        "https://api.telegram.org/bot123456789:ABC_123/getUpdates",
        "token=SECRETVALUE", "ticket=T", "access_token=A", "refresh_token=R",
        "api_key=K", "apikey=K", "key=K", "secret=S", "password=P",
        'GET /x?token=SUPERSECRETVALUE&since=42 HTTP/1.1" 200 OK',
        "Bearer abc123def456ghi", "Authorization: Bearer a.b-c_d",
        "/mc/sessions/" + "a" * 31, "/mc/sessions/" + "b" * 32, "/mc/sessions/" + "c" * 128,
        "/mc/sessions/" + "d" * 129,
        "/s/" + "a" * 31, "/s/" + "b" * 32 + "/devtools", "/s/" + "c" * 128 + " tail",
        "/s/" + "e" * 129,
        "/deliverable-view/" + "tok" * 10 + "/index.html",
        "dv1." + "a" * 15 + "." + "b" * 16,
        "dv1." + "a" * 16 + "." + "b" * 16,
        "next=dv1." + "a" * 16 + "." + "b" * 16,
        "/chat-view/" + "x" * 20 + "/file.pdf",
        "cv1." + "a" * 16 + "." + "b" * 15,
        "cv1." + "a" * 16 + "." + "b" * 16,
        "/api/v1/search?q=hello&format=json",
        "https://engine/search?q=hello&format=json",
        "https://engine/search?a=1&q=hello&format=json",
        "https://engine/search?q=hello%20world&q=again",
        "/search?q=",
        # bare tokens, each minimum and one below
        "ghp_" + "a" * 20, "ghp_" + "a" * 19,
        "gho_" + "a" * 20, "ghu_" + "a" * 20, "ghs_" + "a" * 20, "ghr_" + "a" * 20,
        "github_pat_" + "a" * 20, "github_pat_" + "a" * 19,
        "sk-" + "a" * 20, "sk-" + "a" * 19, "sk-ant-" + "b" * 20,
        "hf_" + "a" * 30, "hf_" + "a" * 29,
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signature",
        "eyJ" + "a" * 10 + ".bbbb.cccc", "eyJ" + "a" * 10 + ".bbbb-cccc",
        "xoxb-" + "a" * 10, "xoxa-" + "a" * 10, "xoxp-" + "a" * 10,
        "xoxr-" + "a" * 10, "xoxs-" + "a" * 10, "xoxb-" + "a" * 9,
        "rk_live_" + "a" * 16, "pk_test_" + "a" * 16, "sk_live_" + "a" * 15,
        "AKIA" + "A1" * 8, "ASIA" + "B2" * 8, "AKIA" + "A1" * 7,
        "AIza" + "a" * 35, "AIza" + "a" * 34,
        "glpat-" + "a" * 20, "glpat-" + "a" * 19,
        "npm_" + "a" * 36, "npm_" + "a" * 35,
        "gsk_" + "a" * 20, "xai-" + "a" * 20,
        "whsec_" + "a" * 16, "tskey-client-" + "a" * 10,
        "SG." + "a" * 16 + "." + "b" * 16,
        "dop_v1_" + "a" * 32, "dpo_v1_" + "a" * 32, "doq_v1_" + "a" * 32,
        "AGE-SECRET-KEY-1" + "A" * 20, "AGE-SECRET-KEY-1" + "A" * 19,
        "https://hooks.slack.com/services/T00/B00/XXXX",
        "hooks.slack.com/services/" + "a" * 19,
        "hooks.slack.com/services/" + "a" * 20,
        "" + "a" * 64, "sha256:" + "a" * 64, "x" + "a" * 64 + "y",
        "a" * 63, "a" * 65,
        # private keys
        _PEM_BEGIN + "\nMIIEvQIBADANBgkq\nMIIEvQIBADAN\n" + _PEM_END,
        _PEM_BEGIN_RSA + "\r\nMIIEvQIBADANBgkq\r\n" + _PEM_END_RSA,
        _PEM_BEGIN_BLOCK + "\n" + "A" * 20 + "\n" + _PEM_END_BLOCK,
        _PEM_BEGIN + "\nMIIEvQIBADANBgkq\nMIIEvQIBADAN\n\nAfter the key, text stays.",
        _PEM_BEGIN,
        _PEM_BEGIN_OPENSSH + "\n" + "B" * 40,
        _PEM_BEGIN_ENCRYPTED + "\n" + "C" * 9,
        _PEM_BEGIN + "\nshort\n" + "D" * 8,
        _PEM_BEGIN + "E" * 16000 + _PEM_END,
        _PEM_BEGIN + "E" * 16001 + _PEM_END,
        # headers / assignments / flags / json / url
        "Cookie: session=abc; theme=dark",
        "Set-Cookie: sid=secret123; Path=/",
        "OPENAI_API_KEY=sk-value", "export ANTHROPIC_API_KEY=value",
        "AWS_SECRET_ACCESS_KEY=value", "API_KEY=value", "TOKEN: value",
        "PASSWORD=value", "client_secret=value", "token: value",
        "input_token=keep-me-not-secret?", "tokens=keep?",
        "x-api-key: abc123", "X-API-KEY: abc123",
        "Authorization: Basic dXNlcjpwYXNz", "authorization: Token abcdef",
        "authorization: Bearer abc.def",
        "--api-key abc", "--api_key=abc", "--apikey abc", "--token=abc",
        "--secret abc", "--password abc", "--tokenizer value",
        '"OPENAI_API_KEY": "value"', "'api_key': 'value'",
        '{"apiKey":"value"}', '{"api-key": "value"}',
        '{"api_key": "a\'b"}', "{'api_key': 'a\"b'}",
        '{"api_key": "value"}', '"x-token": "value"', '"my-token": "value"',
        '"api__key": "value"', '"token":', '"token": "unterminated',
        "password=abc", "password = abc", "PASSWORD=abc",
        "postgresql://dbuser:s3cr3t-passw0rd@db.internal:5432/mc",
        "http://localhost:3000/@vite/client",
        "http://user:@host/x", "://user:pass@host/x", "scheme://u:p@h/a:b",
        # boundary wrappers and cut fragments
        'SECRET = "ghp_' + "a" * 20 + '"',
        "line one\n\nBearer abc123\ttoken=xyz\nend",
        "tokenabcdefgh", "ghp", "sk-", "-----BEGIN ", "dv1.",
        # near-miss boundaries for every predicate/quantifier
        "/bot:abc", "/bot123:", "/bot123:abc", "/bot123:a-b_c",
        "token=", "token= ", "token=a&b", "token=\"a\"", "token=<a>",
        "Bearer", "Bearer ", "Bearer\t", "Bearer  x.y-z_1",
        "/deliverable-view/", "/deliverable-view/a b", "/chat-view/",
        "dv1." + "a" * 16 + "." + "b" * 15, "dv1." + "a" * 15 + "." + "b" * 16,
        "cv1." + "a" * 16 + "." + "b" * 15, "cv1." + "a" * 15 + "." + "b" * 16,
        "/search?x=1", "/search?x=1&q=ok", "/search?q=a&q=b",
        "/search?q=a/search?b&q=c", "/search?q=a&x=1&q=b", "/search?q=a&b=/search?q=c",
        "/search?q=a/search?q=b", "/search?q=foo&bar=baz", "/search?&q=x",
        "/search?q=a\n/search?q=b", "a/search?q=1 b/search?q=2",
        "eyJ..a", "eyJ.a.b", "eyJ.a.", "eyJ..", "sk-ant-" + "a" * 19,
        "pk_test_" + "a" * 15, "AKIA" + "A1" * 8, "AKIA" + "A1" * 7,
        "AIza" + "a" * 35, "AIza" + "a" * 34, "gsk_" + "a" * 19,
        "xai-" + "a" * 19, "whsec_" + "a" * 15, "tskey-client-" + "a" * 9,
        "tskey--aaaaaaaaaa", "SG." + "a" * 15 + "." + "b" * 16,
        "SG." + "a" * 16 + "." + "b" * 15, "doq_v1_" + "a" * 32,
        "dop_v1_" + "a" * 31, "AGE-SECRET-KEY-1" + "A" * 19,
        "hooks.slack.com/services/" + "a" * 19,
        _PEM_END,
        _PEM_BEGIN + "\n1234567\n",
        _PEM_BEGIN + "\n12345678\n",
        _PEM_BEGIN + "\n" + "A" * 100 + "\n",
        _PEM_BEGIN + "\n" + "A" * 101 + "\n",
        _PEM_BEGIN + "\r\n12345678\r\n",
        "Cookie:", "Cookie:\n", "Cookie:\n\n\n", "Cookie: x",
        "TOKEN=", "TOKEN= ", "TOKEN:", "TOKEN: ", "TOKENS=foo",
        "x-api-key:", "x-api-key: ", "x-api-key:  abc",
        "Authorization: Basic", "Authorization: Basic ", "Authorization: Digest x",
        "Authorization: Token", "Authorization: Token ", "Authorization: Token abc",
        "--token", "--token=", "--token==x", "--tokenizer value", "--token  abc",
        '"token": "v"', "'token': 'v'", '"api_key": "v"', '"apikey": "v"',
        '"api-key": "v"', '"API-KEY": "v"', '"Api_Key": "v"', '"mytokenkey": "v"',
        '"tokenish": "v"', '"passwords": "v"', '"token": ""', "'token': ''",
        '"token": "v\'w"', "'token': 'v\"w'", '"api--key": "v"', '"api__key": "v"',
        "password=", "password= ", "passwordxz=x", "password : x",
        "://user:@host", "://user:p@host", "://:p@host", "://user:p@host/a@b",
        "://user:p@host/x:y@z", "http://u:p@h:8080/a",
    ]
    # Cut every long secret at a middle and near-end position.
    cut: list[str] = []
    for s in out:
        if len(s) > 12:
            for cut_at in (len(s) // 3, len(s) // 2, len(s) - 3, 12):
                if 0 < cut_at < len(s):
                    cut.append(s[:cut_at])
                    cut.append(s[cut_at:])
    out.extend(cut)
    return out


def _random_mixes(seed: int = 20270101) -> list[str]:
    rng = random.Random(seed)
    blocks = _secrets()
    # Strip wrappers to get pattern building blocks too.
    building = list(blocks)
    separators = [" ", "\n", "\t", "&", ";", ",", ":", "=", '"', "'", "(", ")", "{", "}",
                  "/", "\\", "-", "_", ".", "|", "\r\n", ""]
    noise = ["a", "A", "0", "f", "x", "/", "-", "_", ".", ":", "=", " ", '"', "'", "<", ">"]
    out: list[str] = []
    for _ in range(3500):
        parts: list[str] = []
        for _ in range(rng.randint(1, 5)):
            if rng.random() < 0.3:
                parts.append("".join(rng.choice(noise) for _ in range(rng.randint(0, 12))))
            else:
                parts.append(rng.choice(building))
            parts.append(rng.choice(separators))
        text = "".join(parts)
        out.append(text[:rng.randint(1, 600)])
    return out


_CORPUS = _secrets() + _random_mixes()


def _sample_extra() -> tuple[str, ...]:
    return ("sk-planted-secret-value", "short", "another-long-env-value")


def _diff_report(old: str, new: str) -> str:
    # Keep failures readable while showing every differing sample in a run.
    for i, (a, b) in enumerate(zip(old, new)):
        if a != b:
            lo = max(0, i - 40)
            hi = min(max(len(a), len(b)), i + 80)
            return f"at {i}: old={a[lo:hi]!r} new={b[lo:hi]!r}"
    return f"length old={len(old)} new={len(new)}"


def test_mask_text_matches_frozen_old_on_full_corpus():
    extra = _sample_extra()
    differences: list[tuple[str, str, str]] = []
    for text in _CORPUS:
        old = old_mask_text(text, extra)
        new = R.mask_text(text, extra)
        if old != new:
            differences.append((text, old, new))
    assert not differences, (
        f"{len(differences)} differences, first 5:\n"
        + "\n".join(
            f"input={t[:160]!r}\n  old={o[:200]!r}\n  new={n[:200]!r}\n  {_diff_report(o, n)}"
            for t, o, n in differences[:5]
        )
    )


from app import secret_forms as _S

_NEW_FORM_PATTERNS = (
    _S.BARE_TOKENS,
    _S.HEX64,
    _S._PRIVATE_KEY_BEGIN,
    _S._COOKIE_HEADER,
    _S._ENV_STYLE_SECRET,
    _S._HEADER_SECRET,
    _S._AUTH_SCHEME_SECRET,
    _S._CLI_FLAG_SECRET,
    _S._JSON_KEY_SECRET,
    _S._URL_USERINFO_SECRET,
)


def _has_new_log_form(text: str) -> bool:
    """True when a form the old log masker did not know can match `text`."""
    if _S._jwt_matches(text):
        return True
    return any(pattern.search(text) for pattern in _NEW_FORM_PATTERNS)


def test_redact_secrets_matches_frozen_old_on_full_corpus():
    differences: list[tuple[str, str, str]] = []
    for text in _CORPUS:
        old = old_redact_secrets(text)
        new = redact_secrets(text)
        if old == new:
            continue
        # A difference is allowed only when the shared list contains a form
        # the old log masker did not know; old-form-only text stays exact.
        if not _has_new_log_form(text):
            differences.append((text, old, new))
    assert not differences, (
        f"{len(differences)} differences, first 5:\n"
        + "\n".join(
            f"input={t[:160]!r}\n  old={o[:200]!r}\n  new={n[:200]!r}\n  {_diff_report(o, n)}"
            for t, o, n in differences[:5]
        )
    )
    # Every old-masked shape in the fixed corpus keeps its exact bytes and
    # marker; only newly shared forms may change the output.
    for text in _secrets():
        old = old_redact_secrets(text)
        if old != text:
            assert redact_secrets(text) == old, text


def test_mask_tree_matches_frozen_old_on_nested_corpus():
    sample_texts = _secrets()[:80] + _random_mixes(seed=77)[:40]
    tree = {
        "events": [
            {"detail": {"api_key": "Zq9x" * 4, "password": "pw", "input_tokens": 12}},
            {"detail": {"headers": {"Authorization": "Basic Zq9x"}, "note": t}},
            {"detail": {"note": t, "cookie": "abc=def"}},
        ]
        for t in sample_texts
    }
    assert R.mask_tree(tree) == old_mask_tree(tree)


#: The first corpus did not catch the PEM overlap leak: its private-key
#: samples listed complete markers, and the random mixes always put a
#: separator between blocks, so two headers sharing their five dashes
#: (``-----END ...-----BEGIN ...-----BEGIN ...-----``) never occurred.
def _changed_pattern_blocks() -> list[str]:
    return [
        # search segment rebuild
        "/search?", "q=", "&q=", "&", "/search?q=", "/search?x=1", "a", " ",
        "\n", "#", '"', "'", "<", ">",
        # JSON key pattern
        '"', "'", "token", "secret", "password", "api-key", "api_key",
        "apikey", "api", ":", "v", "{", "}",
        # private-key markers and their pieces, including shared dashes
        "-----", "BEGIN " "PRIVATE KEY-----", "END " "PRIVATE KEY-----",
        _PEM_BEGIN, _PEM_END, _PEM_BEGIN_RSA, _PEM_END_RSA,
        _PEM_BEGIN_BLOCK, _PEM_END_BLOCK, "ONE-----", "-----BEGIN ",
        "\r", "\r\n", "\n", "A" * 7, "A" * 8, "A" * 100, "A" * 101,
        "A" * 15999, "B" * 16000, "C" * 16001, "x",
        # JWT / bare-token shape
        "eyJ", "eyJ-", "eyJ.a.b", "eyJ-aaaaaa.bbbb.cccc", ".", "-", "_",
        "a" * 20, "é", "sk-" + "a" * 20,
    ]


def _changed_pattern_random_mixes(seed: int = 20270102) -> list[str]:
    rng = random.Random(seed)
    blocks = _changed_pattern_blocks()
    separators = ["", " ", "\n", "\r\n", ".", "-", "/", ":", "&"]
    return [
        "".join(
            rng.choice(blocks) + rng.choice(separators)
            for _ in range(rng.randint(1, 5))
        )
        for _ in range(3000)
    ]


def _fixed_changed_cases() -> list[str]:
    shared = _PEM_END + _PEM_BEGIN[5:] + _PEM_BEGIN[5:]
    overlap = (
        "----------BEGIN BEGIN " "PRIVATE KEY----------END "
        "PRIVATE KEY-----BEGIN " "PRIVATE KEY-----BEGIN " "PRIVATE KEY-----"
    )
    return [
        "/search?" * 500,
        '"' + "tokentoken" * 500,
        shared + "\n" + "A" * 20 + "\n",
        overlap,
        "eyJ-" * 500,
    ]


def test_changed_patterns_match_frozen_old_on_random_mixes():
    samples = _fixed_changed_cases() + _changed_pattern_random_mixes()
    differences: list[tuple[str, str, str]] = []
    for text in samples:
        old = old_mask_text(text)
        new = R.mask_text(text)
        if old != new:
            differences.append((text, old, new))
        old_log = old_redact_secrets(text)
        new_log = redact_secrets(text)
        if old_log != new_log and not _has_new_log_form(text):
            differences.append((text, old_log, new_log))
    assert not differences, (
        f"{len(differences)} differences, first 5:\n"
        + "\n".join(
            f"input={t[:200]!r}\n  old={o[:250]!r}\n  new={n[:250]!r}"
            for t, o, n in differences[:5]
        )
    )


_OLD_LOG_UNITS = (
    "/bot" + "123456789" + ":" + "ABCdef_ghi-123" + "/sendMessage",
    "token=" + "SECRETVALUE", "ticket=T", "access_token=A", "refresh_token=R",
    "api_key=K", "apikey=K", "key=K", "secret=S", "password=P",
    "Bearer " + "abc123def456ghi",
    "/mc/sessions/" + "a" * 32,
    "/s/" + "b" * 32 + "/devtools",
    "/deliverable-view/" + "tok" * 10 + "/index.html",
    "dv1." + "a" * 16 + "." + "b" * 16,
    "/chat-view/" + "x" * 20 + "/file.pdf",
    "cv1." + "a" * 16 + "." + "b" * 16,
    "/api/v1/search?q=hello&format=json",
    "https://engine/search?q=hello&format=json",
    "https://engine/search?a=1&q=hello&format=json",
)
_OLD_LOG_SEPS = (" ", "\n", "&", ";", ",", ":", "=", '"', "'", "/", "-", "_", ".", "|", "")


def test_no_value_hidden_before_is_readable_now():
    """Other bytes are fine where a new form stands in the line; a value the
    old maskers took away and the new ones leave is not."""
    words = (
        "token", "Token", "apiKey", "password", "SECRET", "=", ": ", '": "', '"', "'", "&", " ", "\n", "/", "@",
        "://u:", "--api-key ", "Bearer ", "Cookie: ", "x-api-key: ", "Authorization: Basic ", "/s/", "/mc/sessions/",
        "/search?q=", "/search?a=1&q=", "sk-", "ghp_", "hf_", "eyJ", "a1" * 32, "sha256:", "my", "Id",
    )
    rng = random.Random(20270104)
    for _ in range(20000):
        parts, values = [], []
        for _ in range(rng.randint(1, 10)):
            if rng.random() < 0.25:
                value = f"Q{len(values)}Z" + "aB3d" * rng.choice([1, 5, 10])
                values.append(value[:3])
                parts.append(value)
            else:
                parts.append(rng.choice(words))
        text = "".join(parts)
        for old, new in ((old_mask_text, R.mask_text), (old_redact_secrets, redact_secrets)):
            before, after = old(text), new(text)
            assert not [v for v in values if v in after and v not in before], (text, before, after)


def test_random_old_log_lines_change_only_when_a_new_form_matches():
    rng = random.Random(20270103)
    for _ in range(3000):
        line = "".join(
            rng.choice(_OLD_LOG_UNITS) + rng.choice(_OLD_LOG_SEPS)
            for _ in range(rng.randint(1, 3))
        )
        old = old_redact_secrets(line)
        new = redact_secrets(line)
        if old != new:
            assert _has_new_log_form(line), line
    # A random line of ordinary log material stays exactly as it was.
    ordinary = (
        'INFO 172.18.0.7 - "GET /api/v1/tasks/'
        + "bca6d5bd-4d1e-4575-90ea-75b7422702cb"
        + ' HTTP/1.1" 200 OK commit 3f9a0c1d2e4b5a6f7c8d9e0f1a2b3c4d5e6f7a8b '
        + "path /srv/app/data/cache/7f3e9b2a1c4d5e6f/object.bin "
        + "digest sha256:9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"
    )
    assert redact_secrets(ordinary) == old_redact_secrets(ordinary) == ordinary
