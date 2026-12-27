#!/usr/bin/env python3
"""Exact-value tests for acp_context.read_context_parts."""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from acp_context import read_context_parts

RECORDED = (
    "Context window: 1048576 tokens (1% used)\n"
    "  System prompt    [\x1b[38;5;243m░░░░░░░░░░░░░░░░░░░░░\x1b[39m\x1b[38;5;248m░░\x1b[39m\x1b[1m\x1b[38;5;39m░\x1b[22m\x1b[39m] 0%  2612 tokens\n"
    "  System tools     [\x1b[38;5;243m░░░░░░░░░░░░░░░░░░░░░\x1b[39m\x1b[38;5;248m░░\x1b[39m\x1b[1m\x1b[38;5;39m░\x1b[22m\x1b[39m] 0%  4092 tokens\n"
    "  System context   [\x1b[38;5;243m░░░░░░░░░░░░░░░░░░░░░\x1b[39m\x1b[38;5;248m░░\x1b[39m\x1b[1m\x1b[38;5;39m░\x1b[22m\x1b[39m] 0%  120 tokens\n"
    "  Messages         [\x1b[38;5;243m░░░░░░░░░░░░░░░░░░░░░\x1b[39m\x1b[38;5;248m░░\x1b[39m\x1b[1m\x1b[38;5;39m░\x1b[22m\x1b[39m] 0%  1114 tokens\n"
    "  Auto-compact buf [\x1b[38;5;243m████░░░░░░░░░░░░░░░░░\x1b[39m\x1b[38;5;248m░░\x1b[39m\x1b[1m\x1b[38;5;39m░\x1b[22m\x1b[39m] 15%  157286 tokens\n"
    "  Free             [\x1b[38;5;243m████████████████████░\x1b[39m\x1b[38;5;248m░░\x1b[39m\x1b[1m\x1b[38;5;39m░\x1b[22m\x1b[39m] 84%  883352 tokens"
)


def _row(label: str, tokens: str | int) -> str:
    return f"  {label:<16} [█░] 10%  {tokens} tokens"


def test_recorded_answer_exact_values():
    assert read_context_parts(RECORDED, 7938) == {
        "size": 1048576,
        "used": 7938,
        "parts": [
            {"id": "system_prompt", "label": "System prompt", "tokens": 2612},
            {"id": "system_tools", "label": "System tools", "tokens": 4092},
            {"id": "system_context", "label": "System context", "tokens": 120},
            {"id": "messages", "label": "Messages", "tokens": 1114},
        ],
        "reserve": 157286,
        "free": 883352,
    }


def test_skills_label_and_missing_zero_part():
    text = "\n".join([
        "Context window: 1000 tokens (15% used)",
        _row("System prompt", 100),
        _row("Skills", 50),
        _row("Auto-compact buf", 300),
        _row("Free", 550),
    ])
    assert read_context_parts(text, 150) == {
        "size": 1000,
        "used": 150,
        "parts": [
            {"id": "system_prompt", "label": "System prompt", "tokens": 100},
            {"id": "skills", "label": "Skills", "tokens": 50},
        ],
        "reserve": 300,
        "free": 550,
    }


def test_unknown_label_is_other_and_counts_as_used():
    text = "\n".join([
        "Context window: 1000 tokens (20% used)",
        _row("System prompt", 100),
        _row("Tool memory", 100),
        _row("Auto-compact buf", 300),
        _row("Free", 500),
    ])
    assert read_context_parts(text, 200) == {
        "size": 1000,
        "used": 200,
        "parts": [
            {"id": "system_prompt", "label": "System prompt", "tokens": 100},
            {"id": "other", "label": "Tool memory", "tokens": 100},
        ],
        "reserve": 300,
        "free": 500,
    }


def test_wrong_sum_returns_none():
    assert read_context_parts(RECORDED, 7939) is None
    assert read_context_parts(RECORDED, 7000) is None


def test_missing_first_line_returns_none():
    assert read_context_parts(RECORDED.split("\n", 1)[1], 7938) is None


def test_unreadable_number_returns_none():
    assert read_context_parts(
        RECORDED.replace("2612 tokens", "2x12 tokens"), 7938
    ) is None
    assert read_context_parts(
        RECORDED.replace("Context window: 1048576", "Context window: many"),
        7938,
    ) is None


def test_a_line_that_cannot_be_read_returns_none_without_a_sum_to_compare():
    text = "\n".join(["Context window: 1000 tokens (15% used)", _row("System prompt", 100), _row("Messages", "some")])
    assert read_context_parts(text, None) is None


def test_used_reserve_and_free_must_fill_the_window():
    assert read_context_parts(RECORDED.replace("883352 tokens", "883353 tokens"), 7938) is not None
    assert read_context_parts(RECORDED.replace("883352 tokens", "883350 tokens"), 7938) is None


def test_empty_text_returns_none():
    assert read_context_parts("", None) is None


def test_plain_words_return_none():
    assert read_context_parts("Context window is large\nSystem prompt 2612 tokens", None) is None


def test_too_long_text_returns_none():
    padded = RECORDED + " " * (20001 - len(RECORDED))
    assert len(padded) == 20001
    assert read_context_parts(padded, 7938) is None
    assert read_context_parts("x" * 20001, None) is None


def test_thousands_separators():
    text = "\n".join([
        "Context window: 1_048.576 tokens (0% used)",
        _row("System prompt", "2,612"),
        _row("System tools", "4.092"),
        _row("Auto-compact buf", "157_286"),
        _row("Free", "884,586"),
    ])
    assert read_context_parts(text, 6704) == {
        "size": 1048576,
        "used": 6704,
        "parts": [
            {"id": "system_prompt", "label": "System prompt", "tokens": 2612},
            {"id": "system_tools", "label": "System tools", "tokens": 4092},
        ],
        "reserve": 157286,
        "free": 884586,
    }


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("ALL PASS")
