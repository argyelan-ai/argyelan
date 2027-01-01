"""templates/bench/fetch_fonts.py — the brand fonts must end up INSIDE the
generated embedded-fonts.css, never as a CDN reference; a font that cannot
be fetched warns and never stops a normal build, while `BENCH_FONTS_STRICT=1`
keeps exact brand fonts required for the release build.

Live finding (2026-10-22): the renderer's embedded-fonts.css held 18
`url('//cdn.fontshare.com/…')` references — Fontshare quotes its URLs and
lists woff2 + woff + ttf per face; the old regex only matched unquoted
`url(….woff2)`, so Clash Display / General Sans were never inlined and every
video fell back to DejaVu Sans. The container has no network at render time,
so a remote reference is a silently missing font.

No external network here: fake fetchers drive `main()`, and a loopback HTTP
server drives the real bounded `_fetch()`.
"""
from __future__ import annotations

import base64
import importlib.util
import re
import threading
import time
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "templates" / "bench" / "fetch_fonts.py"
_spec = importlib.util.spec_from_file_location("fetch_fonts", _SCRIPT)
fetch_fonts = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fetch_fonts)

# Shape of the real Fontshare CSS (api.fontshare.com/v2/css, 2026-10-22):
# single-quoted protocol-relative URLs, three formats per face.
CLASH_CSS = """/* Clash Display */
@font-face {
  font-family: 'Clash Display';
  src: url('//cdn.fontshare.com/wf/AAA/BBB/CLASH600.woff2') format('woff2'),
       url('//cdn.fontshare.com/wf/AAA/BBB/CLASH600.woff') format('woff'),
       url('//cdn.fontshare.com/wf/AAA/BBB/CLASH600.ttf') format('truetype');
  font-weight: 600;
  font-display: swap;
  font-style: normal;
}
"""
GENERAL_CSS = """/* General Sans */
@font-face {
  font-family: 'General Sans';
  src: url("//cdn.fontshare.com/wf/CCC/DDD/GENERAL400.woff2") format("woff2"),
       url("//cdn.fontshare.com/wf/CCC/DDD/GENERAL400.woff") format("woff"),
       url("//cdn.fontshare.com/wf/CCC/DDD/GENERAL400.ttf") format("truetype");
  font-weight: 400;
  font-display: swap;
  font-style: normal;
}
"""
FONTSHARE_CSS = CLASH_CSS + GENERAL_CSS

# Shape of the Google Fonts css2 response: unquoted absolute https URL.
GOOGLE_CSS = """/* latin */
@font-face {
  font-family: 'JetBrains Mono';
  font-style: normal;
  font-weight: 400;
  font-display: swap;
  src: url(https://fonts.gstatic.com/s/jetbrainsmono/v24/JBM400.woff2) format('woff2');
  unicode-range: U+0000-00FF;
}
"""

FONT_BYTES = b"wOF2-fake-font-bytes"


def _fake_fetch(calls: list[str] | None = None):
    def fetch(url: str) -> bytes:
        if calls is not None:
            calls.append(url)
        if url.startswith("https://api.fontshare.com/"):
            return FONTSHARE_CSS.encode()
        if url.startswith("https://fonts.googleapis.com/"):
            return GOOGLE_CSS.encode()
        if url.endswith(".woff2"):
            return FONT_BYTES
        raise AssertionError(f"unexpected fetch: {url}")

    return fetch


def _separate_fetch(calls: list[str] | None = None):
    """One CSS response per family, like the real per-family API calls."""
    def fetch(url: str) -> bytes:
        if calls is not None:
            calls.append(url)
        if "clash-display" in url:
            return CLASH_CSS.encode()
        if "general-sans" in url:
            return GENERAL_CSS.encode()
        if url.startswith("https://fonts.googleapis.com/"):
            return GOOGLE_CSS.encode()
        if url.endswith(".woff2"):
            return FONT_BYTES
        raise AssertionError(f"unexpected fetch: {url}")

    return fetch


def _remote_url_count(css: str) -> int:
    return len(re.findall(r"url\(\s*['\"]?(?:https?:)?//", css))


# ── embed_fonts_css ──────────────────────────────────────────────────────────


def test_quoted_fontshare_urls_are_inlined_and_no_cdn_reference_remains():
    out = fetch_fonts.embed_fonts_css(FONTSHARE_CSS + GOOGLE_CSS, _fake_fetch())
    # The acceptance grep (concept W0.4): `grep -c cdn.fontshare` must be 0.
    assert "cdn.fontshare" not in out
    assert _remote_url_count(out) == 0
    b64 = base64.b64encode(FONT_BYTES).decode()
    # one inlined woff2 per face — Clash Display, General Sans, JetBrains Mono
    assert out.count(f"url(data:font/woff2;base64,{b64})") == 3


def test_woff_and_ttf_fallbacks_are_dropped_not_fetched():
    calls: list[str] = []
    out = fetch_fonts.embed_fonts_css(FONTSHARE_CSS, _fake_fetch(calls))
    assert not [c for c in calls if c.endswith((".woff", ".ttf"))]
    assert "format('woff')" not in out and 'format("woff")' not in out
    assert "truetype" not in out
    # the declaration stays well-formed: one source, terminated by ";"
    for decl in fetch_fonts._SRC_DECL_RE.findall(out):
        decl = decl[1]
        assert decl.strip().startswith("url(data:font/woff2;base64,")
        assert decl.count("url(") == 1


def test_protocol_relative_url_is_fetched_over_https():
    calls: list[str] = []
    fetch_fonts.embed_fonts_css(FONTSHARE_CSS, _fake_fetch(calls))
    assert "https://cdn.fontshare.com/wf/AAA/BBB/CLASH600.woff2" in calls


def test_face_without_any_woff2_source_is_an_error():
    css = """@font-face {
  font-family: 'Clash Display';
  src: url('//cdn.fontshare.com/x.ttf') format('truetype');
}"""
    with pytest.raises(fetch_fonts.FontEmbedError):
        fetch_fonts.embed_fonts_css(css, _fake_fetch())


def test_html_page_instead_of_a_woff2_font_is_rejected():
    def fetch(url: str) -> bytes:
        return b"<!doctype html><html><body>challenge</body></html>"

    with pytest.raises(fetch_fonts.FontFetchError, match="HTML page"):
        fetch_fonts.embed_fonts_css(GENERAL_CSS, fetch)


def test_oversized_font_download_is_rejected(monkeypatch):
    monkeypatch.setattr(fetch_fonts, "MAX_DOWNLOAD_BYTES", 16)
    with pytest.raises(fetch_fonts.FontFetchError, match="larger than 16"):
        fetch_fonts.embed_fonts_css(GENERAL_CSS, lambda url: b"wOF2" + b"x" * 100)


# ── check_embedded ───────────────────────────────────────────────────────────


def test_check_embedded_rejects_a_remaining_cdn_reference():
    ok = fetch_fonts.embed_fonts_css(FONTSHARE_CSS + GOOGLE_CSS, _fake_fetch())
    fetch_fonts.check_embedded(ok)  # sanity: the good output passes
    broken = ok + "\n@font-face{font-family:'X';src:url('//cdn.fontshare.com/y.woff2');}"
    with pytest.raises(fetch_fonts.FontEmbedError, match="remote"):
        fetch_fonts.check_embedded(broken)


def test_check_embedded_requires_every_brand_family():
    only_mono = fetch_fonts.embed_fonts_css(GOOGLE_CSS, _fake_fetch())
    with pytest.raises(fetch_fonts.FontEmbedError, match="Clash Display"):
        fetch_fonts.check_embedded(only_mono)


# ── bounded real fetch ───────────────────────────────────────────────────────


class _FontServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        status, kind, body, delay, drip = self.server.routes.get(
            self.path, (404, "text/plain", b"not found", 0.0, 0.0)
        )
        if delay:
            time.sleep(delay)
        try:
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if drip:
                for byte in body:
                    self.wfile.write(bytes([byte]))
                    self.wfile.flush()
                    time.sleep(drip)
            else:
                self.wfile.write(body)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass


@pytest.fixture
def font_server():
    server = _FontServer(("127.0.0.1", 0), _Handler)
    server.routes = {}
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", server.routes
    finally:
        server.shutdown()
        server.server_close()


def test_fetch_reports_not_found(font_server):
    base, routes = font_server
    routes["/missing"] = (404, "text/plain", b"not found", 0.0, 0.0)
    with pytest.raises(fetch_fonts.FontFetchError, match="404"):
        fetch_fonts._fetch(f"{base}/missing")


def test_fetch_timeout_stays_bounded(font_server, monkeypatch):
    base, routes = font_server
    monkeypatch.setattr(fetch_fonts, "FETCH_TIMEOUT_S", 0.3)
    routes["/slow"] = (200, "font/woff2", b"wOF2slow", 2.0, 0.0)
    start = time.monotonic()
    with pytest.raises(fetch_fonts.FontFetchError, match="timed out"):
        fetch_fonts._fetch(f"{base}/slow")
    assert time.monotonic() - start < 1.5


def test_fetch_slow_drip_stays_bounded_in_total_time(font_server, monkeypatch):
    base, routes = font_server
    monkeypatch.setattr(fetch_fonts, "FETCH_TIMEOUT_S", 0.4)
    routes["/drip"] = (200, "font/woff2", b"wOF2" + b"x" * 100, 0.0, 0.1)
    start = time.monotonic()
    with pytest.raises(fetch_fonts.FontFetchError, match="timed out"):
        fetch_fonts._fetch(f"{base}/drip")
    assert time.monotonic() - start < 1.5


def test_fetch_size_is_bounded(font_server, monkeypatch):
    base, routes = font_server
    monkeypatch.setattr(fetch_fonts, "MAX_DOWNLOAD_BYTES", 100)
    routes["/big"] = (200, "font/woff2", b"wOF2" + b"x" * 500, 0.0, 0.0)
    with pytest.raises(fetch_fonts.FontFetchError, match="larger than 100"):
        fetch_fonts._fetch(f"{base}/big")


def test_fetch_ok_returns_the_body(font_server):
    base, routes = font_server
    routes["/font.woff2"] = (200, "font/woff2", FONT_BYTES, 0.0, 0.0)
    assert fetch_fonts._fetch(f"{base}/font.woff2") == FONT_BYTES


# ── main(): the Docker build step ────────────────────────────────────────────


def test_main_writes_embedded_css_and_exits_zero(tmp_path):
    out = tmp_path / "fonts" / "embedded-fonts.css"
    rc = fetch_fonts.main(fetch=_separate_fetch(), out_path=out, env={}, sleep=lambda s: None)
    assert rc == 0
    text = out.read_text(encoding="utf-8")
    assert "cdn.fontshare" not in text
    assert _remote_url_count(text) == 0
    assert text.count("@font-face") == 3
    assert out.exists()


def test_main_never_writes_a_remote_reference(tmp_path, monkeypatch, capsys):
    out = tmp_path / "embedded-fonts.css"
    # Inlining does nothing: each family is refused, system fonts stay.
    monkeypatch.setattr(fetch_fonts, "embed_fonts_css", lambda css, fetch: css)
    assert fetch_fonts.main(fetch=_separate_fetch(), out_path=out, env={}, sleep=lambda s: None) == 0
    assert out.read_text(encoding="utf-8") == fetch_fonts.FALLBACK_CSS
    assert len(capsys.readouterr().err.splitlines()) == 3
    # The last gate over the whole file still stops the build.
    out.unlink()
    monkeypatch.setattr(fetch_fonts, "build_css", lambda *_a, **_k: FONTSHARE_CSS)
    assert fetch_fonts.main(fetch=_separate_fetch(), out_path=out, env={}, sleep=lambda s: None) == 1
    assert not out.exists()


def test_main_without_network_warns_and_uses_fallback(tmp_path, capsys):
    def offline(url: str) -> bytes:
        raise urllib.error.URLError("no network")

    out = tmp_path / "embedded-fonts.css"
    rc = fetch_fonts.main(fetch=offline, out_path=out, env={}, sleep=lambda s: None)
    assert rc == 0
    text = out.read_text(encoding="utf-8")
    assert text == fetch_fonts.FALLBACK_CSS
    assert "url(" not in text
    err = capsys.readouterr().err
    for family in fetch_fonts.REQUIRED_FAMILIES:
        assert family in err
    assert len(err.splitlines()) == len(fetch_fonts.REQUIRED_FAMILIES)
    assert "looks different" in err


def test_main_not_found_warns_and_keeps_the_other_fonts(tmp_path, capsys):
    good = _separate_fetch()

    def fetch(url: str) -> bytes:
        if "general-sans" in url:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        return good(url)

    out = tmp_path / "embedded-fonts.css"
    rc = fetch_fonts.main(fetch=fetch, out_path=out, env={}, sleep=lambda s: None)
    assert rc == 0
    text = out.read_text(encoding="utf-8")
    assert "General Sans" not in text
    assert "Clash Display" in text and "JetBrains Mono" in text
    err = capsys.readouterr().err
    assert len(err.splitlines()) == 1
    assert "General Sans" in err and "404" in err
    assert "looks different" in err


@pytest.mark.parametrize("css", [
    "@import url('//cdn.example/x.css');@font-face{font-family:'General Sans';src:url(//c.example/a.woff2);}",
    "@font-face{font-family:'General Sans';src:url(wf/x.woff2);}",
    "@font-face{font-family:'General Sans'}",
], ids=["import", "no-host", "no-src"])
def test_main_an_odd_answer_costs_only_that_font(css, tmp_path, capsys):
    good = _separate_fetch()

    def fetch(url: str) -> bytes:
        if "general-sans" in url:
            return css.encode()
        if url.startswith("wf/"):
            raise ValueError(f"unknown url type: {url!r}")  # what urllib says
        return good(url) if "c.example" not in url else b"wOF2" + b"x" * 20

    out = tmp_path / "embedded-fonts.css"
    assert fetch_fonts.main(fetch=fetch, out_path=out, env={}, sleep=lambda s: None) == 0
    text = out.read_text(encoding="utf-8")
    assert "General Sans" not in text and "Clash Display" in text and "JetBrains Mono" in text
    assert "@import" not in text and _remote_url_count(text) == 0
    err = capsys.readouterr().err
    assert len(err.splitlines()) == 1 and "General Sans missing" in err


def test_a_last_src_without_its_semicolon_is_inlined_too():
    css = "@font-face{font-family:'General Sans';src:url(//c.example/a.woff2) format('woff2')}"
    out = fetch_fonts.embed_fonts_css(css, lambda url: b"wOF2" + b"x" * 20)
    assert _remote_url_count(out) == 0 and "data:font/woff2" in out and out.endswith("}")


def test_half_a_font_is_rejected(monkeypatch):
    class Half:
        status, headers = 200, {"Content-Length": "50000"}
        left = [b"wOF2" + b"x" * 96]

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read1(self, _n):
            return self.left.pop() if self.left else b""

    monkeypatch.setattr(fetch_fonts.urllib.request, "urlopen", lambda *_a, **_k: Half())
    with pytest.raises(fetch_fonts.FontFetchError, match="incomplete"):
        fetch_fonts._fetch("https://c.example/a.woff2")


def test_main_timeout_warns_and_keeps_the_other_fonts(tmp_path, capsys):
    calls = {"n": 0}
    good = _separate_fetch()

    def fetch(url: str) -> bytes:
        if "general-sans" in url:
            calls["n"] += 1
            raise TimeoutError("socket timed out")
        return good(url)

    out = tmp_path / "embedded-fonts.css"
    rc = fetch_fonts.main(fetch=fetch, out_path=out, env={}, sleep=lambda s: None)
    assert rc == 0
    assert calls["n"] == fetch_fonts.FETCH_ATTEMPTS
    text = out.read_text(encoding="utf-8")
    assert "General Sans" not in text and "Clash Display" in text
    err = capsys.readouterr().err
    assert len(err.splitlines()) == 1
    assert "General Sans" in err and "timed out" in err
    assert "looks different" in err


def test_main_html_page_instead_of_a_font_warns_and_skips_that_family(tmp_path, capsys):
    good = _separate_fetch()

    def fetch(url: str) -> bytes:
        if url.endswith(".woff2") and "GENERAL400" in url:
            return b"<!doctype html><html><body>error page</body></html>"
        return good(url)

    out = tmp_path / "embedded-fonts.css"
    rc = fetch_fonts.main(fetch=fetch, out_path=out, env={}, sleep=lambda s: None)
    assert rc == 0
    text = out.read_text(encoding="utf-8")
    assert "General Sans" not in text
    assert "Clash Display" in text and "JetBrains Mono" in text
    assert "PGh0bWw" not in text  # no base64 of the HTML page
    err = capsys.readouterr().err
    assert len(err.splitlines()) == 1
    assert "General Sans" in err and "HTML page" in err
    assert "looks different" in err


def test_main_html_page_instead_of_css_warns_and_keeps_the_other_fonts(tmp_path, capsys):
    good = _separate_fetch()

    def fetch(url: str) -> bytes:
        if "general-sans" in url:
            return b"<!DOCTYPE html>\n<html><body>challenge</body></html>"
        return good(url)

    out = tmp_path / "embedded-fonts.css"
    rc = fetch_fonts.main(fetch=fetch, out_path=out, env={}, sleep=lambda s: None)
    assert rc == 0
    text = out.read_text(encoding="utf-8")
    assert "General Sans" not in text and "Clash Display" in text
    err = capsys.readouterr().err
    assert len(err.splitlines()) == 1
    assert "General Sans" in err and "HTML page" in err


def test_build_css_requests_each_fontshare_family_separately():
    calls: list[str] = []

    def fetch(url: str) -> bytes:
        calls.append(url)
        if "clash-display" in url:
            return CLASH_CSS.encode()
        if "general-sans" in url:
            return GENERAL_CSS.encode()
        if url.startswith("https://fonts.googleapis.com/"):
            return GOOGLE_CSS.encode()
        if url.endswith(".woff2"):
            return FONT_BYTES
        raise AssertionError(f"unexpected fetch: {url}")

    out = fetch_fonts.build_css(fetch, lambda s: None)
    fetch_fonts.check_embedded(out)
    fontshare_urls = [u for u in calls if u.startswith("https://api.fontshare.com/")]
    assert len(fontshare_urls) == 2
    assert all(u.count("f[]=") == 1 for u in fontshare_urls)
    assert any("clash-display" in u for u in fontshare_urls)
    assert any("general-sans" in u for u in fontshare_urls)
    assert out.count("@font-face") == 3


def _missing_general_css_fetch(url: str) -> bytes:
    if url.startswith("https://api.fontshare.com/"):
        return CLASH_CSS.encode()
    if url.startswith("https://fonts.googleapis.com/"):
        return GOOGLE_CSS.encode()
    if url.endswith(".woff2"):
        return FONT_BYTES
    raise AssertionError(f"unexpected fetch: {url}")


def test_main_warns_when_a_family_is_missing_and_keeps_the_rest(tmp_path, capsys):
    out = tmp_path / "embedded-fonts.css"
    rc = fetch_fonts.main(
        fetch=_missing_general_css_fetch, out_path=out, env={}, sleep=lambda s: None
    )
    assert rc == 0
    text = out.read_text(encoding="utf-8")
    assert "General Sans" not in text
    assert "Clash Display" in text and "JetBrains Mono" in text
    assert _remote_url_count(text) == 0
    err = capsys.readouterr().err
    assert len(err.splitlines()) == 1
    assert "General Sans" in err
    assert "DejaVu Sans" in err


def test_main_strict_fails_the_build_when_a_family_is_missing(tmp_path, capsys):
    out = tmp_path / "embedded-fonts.css"
    rc = fetch_fonts.main(
        fetch=_missing_general_css_fetch,
        out_path=out,
        env={"BENCH_FONTS_STRICT": "1"},
        sleep=lambda s: None,
    )
    assert rc == 1
    assert not out.exists()
    err = capsys.readouterr().err
    assert "General Sans" in err and "BENCH_FONTS_STRICT=1" in err


def test_main_strict_fails_on_network_error(tmp_path):
    def offline(url: str) -> bytes:
        raise urllib.error.URLError("no network")

    out = tmp_path / "embedded-fonts.css"
    rc = fetch_fonts.main(
        fetch=offline, out_path=out, env={"BENCH_FONTS_STRICT": "1"}, sleep=lambda s: None
    )
    assert rc == 1
    assert not out.exists()


def test_main_retries_a_flaky_network_before_giving_up(tmp_path):
    attempts = {"n": 0}
    good = _fake_fetch()

    def flaky(url: str) -> bytes:
        if url.startswith("https://api.fontshare.com/") and attempts["n"] < 2:
            attempts["n"] += 1
            raise urllib.error.URLError("blip")
        return good(url)

    out = tmp_path / "embedded-fonts.css"
    rc = fetch_fonts.main(fetch=flaky, out_path=out, env={}, sleep=lambda s: None)
    assert rc == 0
    assert attempts["n"] == 2


def test_strict_switch_is_wired_from_compose_and_env_example():
    """The strict switch is off for normal installs and passed through the
    browser-profile build; the release build of branded videos sets it."""
    repo = Path(__file__).resolve().parents[3]
    dockerfile = (repo / "docker" / "mc-playwright" / "Dockerfile").read_text(encoding="utf-8")
    assert re.search(r"^ARG BENCH_FONTS_STRICT=0$", dockerfile, re.M)

    compose = (repo / "docker-compose.yml").read_text(encoding="utf-8")
    service = compose.split("\n  mc-playwright:\n", 1)[1].split("\n  # ", 1)[0]
    service = re.split(r"\n  [a-z0-9-]+:\n", service, maxsplit=1)[0]
    assert "BENCH_FONTS_STRICT: ${BENCH_FONTS_STRICT:-0}" in service

    env_example = (repo / ".env.example").read_text(encoding="utf-8")
    assert re.search(r"^BENCH_FONTS_STRICT=0$", env_example, re.M)
