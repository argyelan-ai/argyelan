"""Which language an answer is read in: the words of the answer decide."""
from __future__ import annotations

import pytest

from app.services.speech import language as lang

GERMAN_EARLIER = "Der Test ist nicht grün und der Build läuft noch."  # lang-de-ok
ENGLISH_EARLIER = "The answer is not ready and the test is running."


def test_a_german_word_with_an_umlaut_counts_as_german():
    assert lang.detect_language("läuft") == "de"  # lang-de-ok


def test_a_german_word_with_a_sharp_s_counts_as_german():
    assert lang.detect_language("Straße") == "de"  # lang-de-ok


def test_a_list_word_of_each_language():
    assert lang.detect_language("der test") == "de"  # lang-de-ok
    assert lang.detect_language("the test") == "en"


def test_equal_counts_are_undecided():
    assert lang.detect_language("der the") is None  # lang-de-ok
    assert lang.detect_language("") is None
    assert lang.detect_language("Done.") is None


@pytest.mark.parametrize(
    "wrapped",
    [
        'Das ist "the and or but not very".',  # lang-de-ok
        "Das ist „the and or but not very“.",  # lang-de-ok
        "Das ist “the and or but not very”.",  # lang-de-ok
        "Das ist «the and or but not very».",  # lang-de-ok
        "Das ist »the and or but not very«.",  # lang-de-ok
    ],
)
def test_text_in_quotation_marks_is_taken_out(wrapped):
    assert lang.detect_language(wrapped) == "de"  # lang-de-ok


def test_a_fenced_code_block_is_taken_out():
    text = "Das ist nicht kaputt.\n\n```bash\nthe and or but not very\n```\n"  # lang-de-ok
    assert lang.detect_language(text) == "de"  # lang-de-ok


def test_inline_code_is_taken_out():
    text = "Das ist `the and or but not very` nicht kaputt."  # lang-de-ok
    assert lang.detect_language(text) == "de"  # lang-de-ok


def test_a_quoted_line_is_taken_out():
    text = "> the and or but not very\nDas ist nicht kaputt."  # lang-de-ok
    assert lang.detect_language(text) == "de"  # lang-de-ok


def test_links_are_taken_out():
    text = "Das ist nicht [the and or but very](https://example.com/and/or) kaputt."  # lang-de-ok
    assert lang.detect_language(text) == "de"  # lang-de-ok
    text2 = "Das ist nicht https://example.com/the/and/or kaputt."  # lang-de-ok
    assert lang.detect_language(text2) == "de"  # lang-de-ok


def test_a_word_with_a_slash_is_taken_out():
    assert lang.detect_language("backend/app/the/and/or") is None
    text = "Das ist nicht backend/app/the/and/or kaputt."  # lang-de-ok
    assert lang.detect_language(text) == "de"  # lang-de-ok


def test_an_undecided_text_uses_the_newest_decided_earlier_answer():
    assert lang.resolve_language("Done.", ["Done.", GERMAN_EARLIER], "en") == "de"  # lang-de-ok
    assert lang.resolve_language("Done.", [ENGLISH_EARLIER, GERMAN_EARLIER], "de") == "en"  # lang-de-ok


def test_still_undecided_uses_the_interface_language():
    assert lang.resolve_language("Done.", [], "en") == "en"
    assert lang.resolve_language("Done.", [], "de") == "de"  # lang-de-ok
    assert lang.resolve_language("Done.", [], None) == "de"  # lang-de-ok


def test_an_earlier_answer_wins_over_the_interface_language():
    assert lang.resolve_language("Done.", [ENGLISH_EARLIER], "de") == "en"  # lang-de-ok
    assert lang.resolve_language("Done.", [GERMAN_EARLIER], "en") == "de"  # lang-de-ok
