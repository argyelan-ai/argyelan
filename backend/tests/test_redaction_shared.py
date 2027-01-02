"""Shared secret forms: both maskers must know the same shapes.

Every made-up secret is assembled from pieces so no scanner mistakes this
file for a committed key. The list runs through BOTH ``redact_secrets``
(logs) and ``mask_text`` (head transcripts).
"""
from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

import pytest

from app.log_redaction import SecretRedactingFilter, redact_secrets
from app.services.heads import redact as R

_WINDOWS_FIXTURE = (
    Path(__file__).resolve().parents[2]
    / "frontend-v2" / "src" / "__fixtures__" / "windows-secret-commands.json"
)


def _windows_cases() -> list[tuple[str, str, str]]:
    data = json.loads(_WINDOWS_FIXTURE.read_text(encoding="utf-8"))
    return [
        (case["name"], "".join(case["in"]), "".join(case["out"]))
        for case in data["cases"]
    ]


_WINDOWS_CASES = _windows_cases()


@pytest.mark.parametrize("name, text, expected", _WINDOWS_CASES, ids=[c[0] for c in _WINDOWS_CASES])
def test_windows_command_secrets_use_the_shared_table(name, text, expected):
    for label, fn, shown in (
        ("log", redact_secrets, "<REDACTED>"),
        ("mask", R.mask_text, "<redacted>"),
    ):
        assert fn(text) == expected.replace("{HIDDEN}", shown), f"{label}: {name}"


def test_windows_command_quick_check_never_skips_a_masked_form():
    from app import secret_forms as forms

    for name, text, expected in _WINDOWS_CASES:
        if expected != text:
            assert forms.may_contain_secret(text), name


def _secret_forms() -> list[str]:
    sk = "sk-" + "ant-" + "A" * 40
    return [
        # prefixed keys (each shape at and near its bound)
        "ghp_" + "a" * 20,
        "gho_" + "a" * 20,
        "ghu_" + "a" * 20,
        "ghs_" + "a" * 20,
        "ghr_" + "a" * 20,
        "github_pat_" + "a" * 20,
        "sk-" + "a" * 20,
        sk,
        "hf_" + "a" * 30,
        "xoxb-" + "a" * 10,
        "rk_live_" + "a" * 16,
        "pk_test_" + "a" * 16,
        "AKIA" + "A1" * 8,
        "ASIA" + "B2" * 8,
        "AIza" + "a" * 35,
        "glpat-" + "a" * 20,
        "npm_" + "a" * 36,
        "gsk_" + "a" * 20,
        "xai-" + "a" * 20,
        "whsec_" + "a" * 16,
        "tskey-" + "client-" + "a" * 10,
        "SG." + "a" * 16 + "." + "b" * 16,
        "dop_v1_" + "a" * 32,
        "AGE-SECRET-KEY-1" + "A" * 20,
        "hooks.slack.com/services/" + "a" * 20,
        # JWT on its own
        "eyJ" + "a" * 20 + "." + "b" * 20 + "." + "c" * 20,
        # private key block, across lines
        "-----BEGIN " + "PRIVATE KEY-----\n" + "A" * 20 + "\n" + "-----END " + "PRIVATE KEY-----",
        # password in an address
        "postgresql://" + "dbuser" + ":" + "s3cr3t-passw0rd" + "@db.internal:5432/mc",
        "http://" + "user" + ":" + "pw" + "@host/x",
        # Telegram bot path
        "/bot" + "123456789" + ":" + "ABC_123" + "/getUpdates",
        # values behind a name
        "token=" + "S" * 16,
        "Bearer " + "abc123def456ghi",
        "/mc/sessions/" + "a" * 32,
        "/s/" + "b" * 32 + "/devtools",
        "/deliverable-view/" + "tok" * 10 + "/index.html",
        "dv1." + "a" * 16 + "." + "b" * 16,
        "/chat-view/" + "x" * 20 + "/file.pdf",
        "cv1." + "a" * 16 + "." + "b" * 16,
        "https://engine/search?q=" + "private" + "&format=json",
        "Cookie: " + "sid=abc; theme=dark",
        "OPENAI_API_KEY=" + "value",
        "AWS_SECRET_ACCESS_KEY=" + "value",
        "x-api-key: " + "abc123",
        "Authorization: Basic " + "dXNlcjpwYXNz",
        "--api-key " + "abc",
        '{"api_key":"' + "value" + '"}',
        "password=" + "abc",
    ]


_SHARED_SECRETS = _secret_forms()


@pytest.mark.parametrize("secret", _SHARED_SECRETS, ids=lambda s: s.split("\n")[0][:24])
def test_both_maskers_hide_every_shared_form(secret):
    for name, fn in (("log", redact_secrets), ("mask", R.mask_text)):
        out = fn("before " + secret + " after")
        assert secret not in out, f"{name} leaked: {out!r}"
        assert "<REDACTED>" in out or "<redacted>" in out, f"{name} produced no marker: {out!r}"


_REAL_LOG_LINES = [
    'INFO 172.18.0.26:55584 - "GET /api/v1/tasks/bca6d5bd-4d1e-4575-90ea-75b7422702cb HTTP/1.1" 200 OK',
    'HTTP Request: GET https://example.org/v1/models "HTTP/1.1 200 OK"',
    "dispatched commit 3f9a0c1d2e4b5a6f7c8d9e0f1a2b3c4d5e6f7a8b for task-1234",
    "digest sha256:9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
    "path /srv/app/data/cache/7f3e9b2a1c4d5e6f7890/object.bin",
    'HTTP Request: PUT http://localhost:3000/@vite/client "HTTP/1.1 200 OK"',
    "payload c2hhMjU2LWRpZ2VzdC1vZi1zb21ldGhpbmctZWxzZQ==",
]


@pytest.mark.parametrize("line", _REAL_LOG_LINES)
def test_real_log_lines_come_out_unchanged(line):
    assert redact_secrets(line) == line
    assert R.mask_text(line) == line


def _filter_record(msg, *args, name="x", exc_info=None):
    record = logging.LogRecord(
        name=name, level=logging.INFO, pathname=__file__, lineno=1,
        msg=msg, args=args or None, exc_info=exc_info,
    )
    assert SecretRedactingFilter().filter(record) is True
    return record


def test_standalone_key_in_message_and_argument_is_masked():
    key = "sk-" + "ant-" + "A" * 40
    assert key not in _filter_record("saw " + key).getMessage()
    assert key not in _filter_record("saw %s", key).getMessage()


def test_key_cut_in_two_by_an_argument_is_masked():
    tail = "A" * 40
    record = _filter_record("key is sk-" + "ant-%s", tail)
    line = record.getMessage()
    assert "sk-" + "ant-" + tail not in line
    assert "<REDACTED>" in line


def test_uvicorn_access_five_fields_keep_shape_and_mask_key():
    key = "sk-" + "ant-" + "A" * 40
    record = _filter_record(
        '%s - "%s %s HTTP/%s" %d',
        "1.2.3.4:5678", "GET", "/x/" + key, "1.1", 200,
        name="uvicorn.access",
    )
    assert isinstance(record.args, tuple) and len(record.args) == 5
    line = record.getMessage()
    assert key not in line
    assert "/x/" in line and "200" in line


@pytest.mark.parametrize("first", [4, 19, 20, 30])
def test_a_key_cut_into_two_arguments_leaves_no_rest(first):
    body = "A" * first + "Z9" * 15
    line = _filter_record("key %s%s", "sk-" + body[:first], body[first:]).getMessage()
    assert "Z9Z9" not in line and "<REDACTED>" in line


@pytest.mark.parametrize("template, args", [
    ("key_%s used", None), ("key_%(k)s used", "dict"), ("x%s", None), ("key_%s in %s", "two"),
])
def test_a_key_glued_to_a_word_is_masked(template, args):
    key = "sk-" + "ant-" + "A" * 40
    given = ({"k": key},) if args == "dict" else (key, "room") if args == "two" else (key,)
    line = _filter_record(template, *given).getMessage()
    assert "AAAA" not in line and "<REDACTED>" in line


def test_an_ordinary_line_keeps_its_template_and_arguments():
    record = _filter_record("token count %s of %d", "seven", 9)
    assert (record.msg, record.args) == ("token count %s of %d", ("seven", 9))


def test_access_line_with_a_search_is_marked_no_more_often_than_before():
    record = _filter_record(
        '%s - "%s %s HTTP/%s" %d', "1.2.3.4:5678", "GET", "/api/v1/search?q=abc&n=3", "1.1", 200,
        name="uvicorn.access",
    )
    line = record.getMessage()
    assert "abc" not in line and "&n=3" in line and line.count("<REDACTED>") <= 2


_VALUE = "Zq9xVALUE"
_WORDS = (
    "apikey", "apiKey", "ApiKey", "APIKEY", "api_key", "API_KEY", "api-key", "token", "SECRET", "password",
    "pa\u017f\u017fword", "\u017fecret", "to\u212aen", "api\u212aey", "SECRET_ACCESS_KEY",
)
_SHAPES = ('"{k}": "{v}"', "{{'{k}':'{v}'}}", "{k}={v}", "{k}: {v}", "--{k} {v}", "--{k}={v}")


def _spellings() -> list[str]:
    return [
        shape.format(k=before + word + after, v=_VALUE)
        for word in _WORDS for before in ("", "my", "x_", "openai")
        for after in ("", "s", "Id", "Value") for shape in _SHAPES
    ]


def test_the_quick_check_of_the_log_never_skips_a_form():
    """Line by line: what the forms would change, the quick check lets through."""
    from app import secret_forms as forms

    for text in _spellings() + _SHARED_SECRETS:
        full = forms.apply_forms(text, "<REDACTED>", log_gate=forms.legacy_log_gate)
        assert redact_secrets(text) == full, text


def test_a_secret_shaped_name_in_json_is_masked_in_both():
    for name in ("openaiApiKeyValue", "googleApiKeys", "myApiKeyId"):
        text = f'{{"{name}": "{_VALUE}"}}'
        assert _VALUE not in R.mask_text(text) and _VALUE not in redact_secrets(text), name


def test_standalone_key_in_traceback_is_masked():
    key = "sk-" + "ant-" + "A" * 40
    try:
        raise RuntimeError("failed with " + key)
    except RuntimeError:
        record = _filter_record("failed", exc_info=sys.exc_info())
    out = logging.Formatter("%(message)s").format(record)
    assert key not in out
    assert "<REDACTED>" in out


def test_multiline_private_key_block_in_traceback_is_masked():
    block = (
        "-----BEGIN " + "PRIVATE KEY-----\n"
        + "MIIEvQIBADANBgkq\n" + "MIIEvQIBADAN\n"
        + "-----END " + "PRIVATE KEY-----"
    )
    try:
        raise RuntimeError("key:\n" + block + "\nafter")
    except RuntimeError:
        record = _filter_record("failed", exc_info=sys.exc_info())
    out = logging.Formatter("%(message)s").format(record)
    assert "MIIEvQIBADAN" not in out
    assert "<REDACTED>" in out
    assert "after" in out


def test_url_password_in_argument_traceback_and_uvicorn_access():
    password = "Zx9-secret-pass"
    url = "postgresql://" + "dbuser" + ":" + password + "@db.internal:5432/mc"
    assert password not in _filter_record("connect %s", url).getMessage()
    try:
        raise RuntimeError("connect " + url)
    except RuntimeError:
        record = _filter_record("failed", exc_info=sys.exc_info())
    assert password not in logging.Formatter("%(message)s").format(record)
    access = _filter_record(
        '%s - "%s %s HTTP/%s" %d',
        "1.2.3.4:5678", "GET", "/db/" + url, "1.1", 200,
        name="uvicorn.access",
    )
    assert password not in access.getMessage()


def test_jwt_and_private_key_block_in_argument_and_uvicorn_access():
    jwt = "eyJ" + "a" * 20 + "." + "b" * 20 + "." + "c" * 20
    block = (
        "-----BEGIN " + "PRIVATE KEY-----\n"
        + "MIIEvQIBADANBgkq\n"
        + "-----END " + "PRIVATE KEY-----"
    )
    assert jwt not in _filter_record("got %s", jwt).getMessage()
    assert "MIIEvQIBADAN" not in _filter_record("got %s", block).getMessage()
    access = _filter_record(
        '%s - "%s %s HTTP/%s" %d',
        "1.2.3.4:5678", "GET", "/x/" + jwt, "1.1", 200,
        name="uvicorn.access",
    )
    assert jwt not in access.getMessage()
    assert isinstance(access.args, tuple) and len(access.args) == 5
