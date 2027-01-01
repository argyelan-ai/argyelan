#!/usr/bin/env python3
"""Build-time font fetcher for the branded bench video cards.

Downloads Clash Display (500/600/700) + General Sans (400/500/600) from
Fontshare and JetBrains Mono (400/500/700) from Google Fonts, inlines every
.woff2 as a base64 data-URI, and writes a single `embedded-fonts.css` next to
this script.

Licensing: Fontshare's free fonts may be used in a project but its CSS/font
files must NOT be redistributed verbatim in a public repo. So this script
runs at DOCKER BUILD TIME (see Dockerfile) — the generated CSS lives only in
the built image, never in git (.gitignored). No fallback font source is
added: the same two sources with known licences stay in use.

Why the output must hold NO remote URL: the renderer screenshots the cards
in a container without font access at render time — a `url(//cdn…)` left in
the CSS is a silently missing font, and every video then shows DejaVu Sans
instead of the brand fonts. That happened for months: Fontshare quotes its
URLs (`url('//cdn.fontshare.com/….woff2')`) and lists woff2 + woff + ttf per
face; the old regex only matched unquoted `url(….woff2)`, so all 18
Fontshare references stayed remote (live renderer, 2026-10-22).

Failure policy (changed 2027-01-01): a font that cannot be fetched never
stops the build of a normal installation. Each family is attempted on its
own; a missing family is reported in one line (which family, why, and what
looks different then) and the remaining families are still embedded. A
remote reference is never written. `BENCH_FONTS_STRICT=1` (.env, off by
default; nothing in this repository sets it) is for whoever needs exactly
these fonts: any missing family then fails the build.
"""
from __future__ import annotations

import base64
import http.client
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Mapping

HERE = Path(__file__).resolve().parent
# frame.html / outro.html reference `fonts/embedded-fonts.css` (relative) —
# keep that directory layout.
OUT_DIR = HERE / "fonts"
OUT_PATH = OUT_DIR / "embedded-fonts.css"

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

FONT_SOURCES = (
    (
        "Clash Display",
        "https://api.fontshare.com/v2/css?f[]=clash-display@500,600,700",
    ),
    (
        "General Sans",
        "https://api.fontshare.com/v2/css?f[]=general-sans@400,500,600",
    ),
    (
        "JetBrains Mono",
        "https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;500;700"
        "&display=swap&subset=latin",
    ),
)
FONTSHARE_CSS_URLS = tuple(
    url for family, url in FONT_SOURCES if family != "JetBrains Mono"
)
GOOGLE_JBMONO_CSS_URL = FONT_SOURCES[-1][1]

# Every family the templates name.
REQUIRED_FAMILIES = tuple(family for family, _url in FONT_SOURCES)

# What a missing family changes on the rendered cards.
MISSING_IMPACT = {
    "Clash Display": "headlines fall back to sans-serif (DejaVu Sans) and look different",
    "General Sans": "body text falls back to sans-serif (DejaVu Sans) and looks different",
    "JetBrains Mono": "code and labels fall back to monospace and look different",
}

# Every download is bounded in time and size (a woff2 face is ~20-200 KiB).
FETCH_TIMEOUT_S = 20.0
MAX_DOWNLOAD_BYTES = 8 * 1024 * 1024
READ_CHUNK_BYTES = 64 * 1024

FETCH_ATTEMPTS = 3
FETCH_BACKOFF_S = 3.0
WOFF2_MAGIC = b"wOF2"

FALLBACK_CSS = "/* fetch_fonts.py: no brand fonts fetched — system-font fallback */\n"

# One `src:` declaration up to its terminating ";" — a url(…) counts as one
# atomic unit, so the ";" inside "data:font/woff2;base64," never ends it. The
# last declaration of a block may go without its ";".
_SRC_DECL_RE = re.compile(r"(src\s*:)((?:url\([^)]*\)|[^;}])*)(;|(?=\}))")
# Split the source list at the commas BETWEEN sources (a source starts with
# url( or local( ) — never inside a url().
_SRC_SPLIT_RE = re.compile(r",\s*(?=(?:url|local)\s*\()")
# url(…) with no, single or double quotes.
_URL_RE = re.compile(r"""url\(\s*(['"]?)(.*?)\1\s*\)""")
# Any url() pointing off-box: http(s):// or protocol-relative //.
_REMOTE_URL_RE = re.compile(r"""url\(\s*['"]?(?:https?:)?//""")

Fetch = Callable[[str], bytes]


class FontEmbedError(RuntimeError):
    """The generated CSS would not carry a usable/embedded brand font."""


class FontFetchError(RuntimeError):
    """One download failed (HTTP error, timeout, size limit, wrong content)."""


def _one_line(value: object) -> str:
    return " ".join(str(value).split())


def _looks_like_html(data: bytes) -> bool:
    head = data[:512].lstrip().lower()
    return head.startswith((b"<!doctype html", b"<html", b"<head", b"<body")) or b"<html" in head[:200]


def _set_socket_timeout(resp: object, seconds: float) -> None:
    fp = getattr(resp, "fp", None)
    for obj in (getattr(fp, "raw", None), fp):
        sock = getattr(obj, "_sock", None)
        if sock is not None:
            try:
                sock.settimeout(max(0.001, seconds))
            except OSError:
                pass
            return


def _fetch(url: str) -> bytes:
    """One bounded HTTPS GET: total wall-clock deadline and maximum size."""
    deadline = time.monotonic() + FETCH_TIMEOUT_S

    def remaining() -> float:
        left = deadline - time.monotonic()
        if left <= 0:
            raise FontFetchError(f"download timed out after {FETCH_TIMEOUT_S:g}s")
        return left

    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=remaining()) as resp:  # noqa: S310 — build-time only
            status = getattr(resp, "status", 200)
            if status != 200:
                raise FontFetchError(f"HTTP {status}")
            chunks: list[bytes] = []
            total = 0
            while True:
                _set_socket_timeout(resp, remaining())
                size = min(READ_CHUNK_BYTES, MAX_DOWNLOAD_BYTES - total + 1)
                read = getattr(resp, "read1", None) or resp.read
                try:
                    chunk = read(size)
                except (TimeoutError, socket.timeout) as exc:
                    raise FontFetchError(
                        f"download timed out after {FETCH_TIMEOUT_S:g}s"
                    ) from exc
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_DOWNLOAD_BYTES:
                    raise FontFetchError(f"download larger than {MAX_DOWNLOAD_BYTES} bytes")
                chunks.append(chunk)
            # A connection that breaks off raises nothing in read1().
            expected = resp.headers.get("Content-Length") if getattr(resp, "headers", None) else None
            if expected and expected.isdigit() and total != int(expected):
                raise FontFetchError(f"download incomplete ({total} of {expected} bytes)")
            return b"".join(chunks)
    except FontFetchError:
        raise
    except urllib.error.HTTPError as exc:
        raise FontFetchError(f"HTTP {exc.code} {exc.reason}") from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            raise FontFetchError(f"download timed out after {FETCH_TIMEOUT_S:g}s") from exc
        raise FontFetchError(_one_line(exc.reason)) from exc
    except (TimeoutError, socket.timeout) as exc:
        raise FontFetchError(f"download timed out after {FETCH_TIMEOUT_S:g}s") from exc
    except (OSError, http.client.HTTPException, ValueError) as exc:  # ValueError: no usable address
        raise FontFetchError(_one_line(exc)) from exc


def _download(url: str, fetch: Fetch) -> bytes:
    data = fetch(url)
    if len(data) > MAX_DOWNLOAD_BYTES:
        raise FontFetchError(f"download larger than {MAX_DOWNLOAD_BYTES} bytes")
    return data


def _fetch_woff2(url: str, fetch: Fetch) -> bytes:
    data = _download(url, fetch)
    if _looks_like_html(data):
        raise FontFetchError("HTML page returned instead of a woff2 font")
    if not data.startswith(WOFF2_MAGIC):
        raise FontFetchError("response is not a woff2 font (missing wOF2 header)")
    return data


def _absolute(url: str) -> str:
    return "https:" + url if url.startswith("//") else url


def _embed_source_list(sources: str, fetch: Fetch) -> str:
    """Keep the woff2 source of one @font-face (inlined as a data URI) and
    `local()` sources; drop the woff/ttf fallbacks — Chromium reads woff2,
    and every extra format would only be another remote reference."""
    kept: list[str] = []
    has_woff2 = False
    for item in _SRC_SPLIT_RE.split(sources.strip()):
        item = item.strip()
        if item.startswith("local"):
            kept.append(item)
            continue
        match = _URL_RE.search(item)
        if match is None:
            continue
        url = match.group(2).strip()
        if url.startswith("data:"):
            kept.append(item)
            has_woff2 = has_woff2 or url.startswith("data:font/woff2")
            continue
        if not url.split("?", 1)[0].endswith(".woff2"):
            continue  # woff / ttf / otf fallback — dropped
        b64 = base64.b64encode(_fetch_woff2(_absolute(url), fetch)).decode("ascii")
        kept.append("url(data:font/woff2;base64," + b64 + ") format('woff2')")
        has_woff2 = True
    if not has_woff2:
        raise FontEmbedError(f"@font-face without a woff2 source: {sources.strip()[:120]}")
    return " " + ", ".join(kept)


def embed_fonts_css(css_text: str, fetch: Fetch) -> str:
    """Rewrite every `src:` declaration so it only holds inlined woff2 data
    URIs (plus local() sources). Raises FontEmbedError for a face without a
    woff2 source."""

    def _replace(match: re.Match) -> str:
        return match.group(1) + _embed_source_list(match.group(2), fetch) + match.group(3)

    return _SRC_DECL_RE.sub(_replace, css_text)


def _format_face_error(family: str, exc: BaseException) -> str:
    detail = _one_line(exc)
    return f"{family} missing ({detail}); {MISSING_IMPACT[family]}"


def check_embedded(
    css_text: str, *, required_families: tuple[str, ...] = REQUIRED_FAMILIES
) -> None:
    """The gate the build relies on: no remote url() left, and every
    requested family has at least one @font-face. Raises FontEmbedError."""
    if re.search(r"@import\b", css_text):
        raise FontEmbedError("the CSS imports another file")
    remote = _REMOTE_URL_RE.findall(css_text)
    if remote:
        raise FontEmbedError(f"{len(remote)} remote font reference(s) left in the CSS")
    for family in required_families:
        if not re.search(r"font-family\s*:\s*['\"]?" + re.escape(family), css_text):
            raise FontEmbedError(f"no @font-face for {family!r}")


def _fetch_with_retry(fetch: Fetch, url: str, sleep: Callable[[float], None]) -> bytes:
    last: Exception | None = None
    for attempt in range(FETCH_ATTEMPTS):
        try:
            return _download(url, fetch)
        except (FontFetchError, urllib.error.URLError, OSError, TimeoutError,
                http.client.HTTPException) as exc:
            last = exc
            if attempt + 1 < FETCH_ATTEMPTS:
                if isinstance(exc, FontFetchError) and "HTTP 404" in str(exc):
                    break  # not found will not appear on retry
                sleep(FETCH_BACKOFF_S * (attempt + 1))
    assert last is not None
    if isinstance(last, FontFetchError):
        raise last
    if isinstance(last, urllib.error.HTTPError):
        raise FontFetchError(f"HTTP {last.code} {last.reason}") from last
    if isinstance(last, urllib.error.URLError) and isinstance(
        last.reason, (TimeoutError, socket.timeout)
    ):
        raise FontFetchError(f"download timed out after {FETCH_TIMEOUT_S:g}s") from last
    if isinstance(last, (TimeoutError, socket.timeout)):
        raise FontFetchError(f"download timed out after {FETCH_TIMEOUT_S:g}s") from last
    raise FontFetchError(_one_line(last)) from last


def _family_css(
    family: str,
    url: str,
    fetch: Fetch,
    sleep: Callable[[float], None],
) -> str:
    raw = _fetch_with_retry(fetch, url, sleep)
    if _looks_like_html(raw):
        raise FontFetchError("HTML page returned instead of CSS")
    css = raw.decode("utf-8", errors="replace")
    if not re.search(r"font-family\s*:\s*['\"]?" + re.escape(family), css):
        raise FontFetchError(f"no @font-face for {family!r} in the response")

    def retrying(source_url: str) -> bytes:
        return _fetch_with_retry(fetch, source_url, sleep)

    # Checked per family: one odd answer costs this font, not the build.
    embedded = embed_fonts_css(css, retrying)
    check_embedded(embedded, required_families=(family,))
    if "url(data:font/woff2" not in embedded:
        raise FontFetchError("no font file in the response")
    return embedded


def build_css(
    fetch: Fetch,
    sleep: Callable[[float], None],
    *,
    missing: list[tuple[str, str]] | None = None,
) -> str:
    """Build the CSS family by family. If `missing` is given, a failed family
    is skipped and recorded there; without it, a failure raises (old strict
    helper behaviour)."""
    parts: list[str] = []
    for family, url in FONT_SOURCES:
        try:
            parts.append(_family_css(family, url, fetch, sleep))
        except (FontFetchError, FontEmbedError, ValueError) as exc:
            if missing is None:
                if isinstance(exc, FontFetchError):
                    raise FontEmbedError(_format_face_error(family, exc)) from exc
                raise
            missing.append((family, _one_line(exc)))
    return "\n\n".join(part for part in parts if part)


def main(
    *,
    fetch: Fetch = _fetch,
    out_path: Path = OUT_PATH,
    env: Mapping[str, str] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    env = os.environ if env is None else env
    strict = env.get("BENCH_FONTS_STRICT", "").strip() == "1"
    missing: list[tuple[str, str]] = []
    embedded = build_css(fetch, sleep, missing=missing)
    try:
        check_embedded(embedded, required_families=())
    except FontEmbedError as exc:
        print(f"fetch_fonts: ERROR — {_one_line(exc)}; refusing to write a CSS "
              f"with a remote font reference.", file=sys.stderr)
        return 1

    if strict and missing:
        for family, reason in missing:
            print(f"fetch_fonts: ERROR — {_format_face_error(family, FontFetchError(reason))}; "
                  f"failing the build because BENCH_FONTS_STRICT=1.", file=sys.stderr)
        return 1

    for family, reason in missing:
        print(f"fetch_fonts: WARNING — {_format_face_error(family, FontFetchError(reason))}; "
              f"bench videos keep the other fonts.", file=sys.stderr)

    if not embedded.strip() or "@font-face" not in embedded:
        embedded = FALLBACK_CSS
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(embedded, encoding="utf-8")
    faces = embedded.count("@font-face")
    print(f"fetch_fonts: wrote {out_path} ({len(embedded)} bytes, {faces} faces, 0 remote)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
