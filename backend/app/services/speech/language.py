"""Which language an answer is read in.

The text is worked on before it is cleaned for speech. Code, quoted lines,
quoted text, links and words with a slash say nothing about the language of
the answer, so they are taken out first. The remaining words are counted
against the word lists of the dictation cleanup (one list each, never copied);
an umlaut or sharp s counts as German. The larger count wins; a tie is
undecided.

When undecided, the newest decided earlier answer of the same chat decides
(the browser sends a few, newest first). Still undecided, the interface
language is used, as before.
"""
from __future__ import annotations

import re
from collections.abc import Iterable

from app.services.dictation.cleanup import _ENGLISH, _GERMAN, _WORD

# Bounds of the optional ``earlier`` list: the page mirrors them, and the route
# refuses more so one request cannot carry an arbitrary history.
EARLIER_MAX = 5
EARLIER_MAX_CHARS = 4_000

_UMLAUT = re.compile(r"[äöüß]")  # lang-de-ok

# Unbounded look-to-the-end patterns take quadratic time; every end is bounded.
_FENCE = re.compile(r"^[ \t]*(```|~~~).*?(?:^[ \t]*\1[ \t]*$|\Z)", re.S | re.M)
_INLINE_CODE = re.compile(r"(?<!`)(`{1,3})(?!`)([^`\n]{1,2000}?)(?<!`)\1(?!`)", re.S)
_QUOTED_LINE = re.compile(r"^[ \t]*(?:>[ \t]?)+.*$", re.M)
# A quotation never holds its own opening sign: a run of openers fails at once
# instead of scanning its full bound from every one of them.
_QUOTED = re.compile(
    r'"[^"\n]{0,2000}"'
    r"|„[^„“”\n]{0,2000}[“”]"
    r"|“[^“”\n]{0,2000}”"
    r"|‚[^‚‘\n]{0,2000}‘"
    r"|‘[^‘’\n]{0,2000}’"
    r"|«[^«»\n]{0,2000}»"
    r"|»[^»«\n]{0,2000}«"
    r"|‹[^‹›\n]{0,2000}›"
    r"|(?<!\w)'[^'\n]{1,500}'(?!\w)"
)
# The same for links: the text stops at the next opening bracket.
_MD_LINK = re.compile(r"!?\[[^\[\]\n]{0,500}\]\([^)\[\n]{0,2000}\)")
_REFLINK = re.compile(r"!?\[[^\[\]\n]{0,500}\]\[[^\[\]\n]{0,500}\]")
_AUTOLINK = re.compile(r"<(?:https?|ftp)://[^<>\s]{1,2000}>", re.I)
_URL = re.compile(r"\b(?:https?://|ftp://|www\.)[^\s<>()\[\]]+", re.I)
# Only from the start of a word, and never giving characters back: a long word
# without a slash is looked at once, not once from each of its characters.
_SLASH_WORD = re.compile(r"(?<!\S)[^\s/]*+/\S*")


def _without_noise(text: str) -> str:
    for pattern in (
        _FENCE, _INLINE_CODE, _QUOTED_LINE, _QUOTED,
        _MD_LINK, _REFLINK, _AUTOLINK, _URL, _SLASH_WORD,
    ):
        text = pattern.sub(" ", text)
    return text


def detect_language(text: str) -> str | None:
    """``de`` or ``en`` by the words of the answer, or ``None`` on a tie."""
    words = [w.lower() for w in _WORD.findall(_without_noise(text or ""))]
    german = sum(1 for w in words if w in _GERMAN or _UMLAUT.search(w))
    english = sum(1 for w in words if w in _ENGLISH)
    if german > english:
        return "de"
    if english > german:
        return "en"
    return None


def resolve_language(text: str, earlier: Iterable[str] = (), interface: str | None = None) -> str:
    """The language of the voice: answer, newest decided earlier answer, then
    the interface language (German when nothing is given)."""
    found = detect_language(text)
    if found:
        return found
    for previous in earlier or ():
        found = detect_language(previous)
        if found:
            return found
    return interface or "de"
