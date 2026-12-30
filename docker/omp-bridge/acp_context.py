"""What fills the context window: omp's own answer to `/context` as exact
token parts or nothing, and how long parts that were read stay true."""
from __future__ import annotations

import re

_MAX_CHARS = 20000
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_SIZE_RE = re.compile(r"^Context window:\s+(\d[\d.,_]*)\s+tokens\b")
_PART_RE = re.compile(
    r"^\s*(?P<label>[^\[\]]+?)\s*\[[^\]]*\]\s*"
    r"[0-9]+(?:\.[0-9]+)?%\s+(?P<tokens>\d[\d.,_]*)\s+tokens\s*$"
)
_IDS = {
    "System prompt": "system",
    "System tools": "tools",
    "System context": "memory",
    "Skills": "skills",
    "Messages": "messages",
}
_RESERVE_LABEL = "Auto-compact buf"
_FREE_LABEL = "Free"


#: omp's command. It is run by omp itself: no model call, nothing in the
#: conversation (measured, 18.14.2). It ENDS a prompt that runs.
COMMAND = "context"


def is_report(text: object) -> bool:
    """The first line of the answer, whatever its rows look like."""
    return isinstance(text, str) and _SIZE_RE.match(_ANSI_RE.sub("", text[:400]).lstrip()) is not None


def _counted(split: object) -> int | None:
    """The sum of the parts; None for anything that is no list of parts."""
    parts = split.get("parts") if isinstance(split, dict) else None
    if not isinstance(parts, list) or not parts:
        return None
    tokens = [p.get("tokens") if isinstance(p, dict) else None for p in parts]
    return sum(tokens) if all(type(n) is int and n >= 0 for n in tokens) else None


def with_parts(reading: dict, before: object) -> dict:
    """A new total, with the parts of the reading before it: they keep the
    time they were counted at. Not when the total is below them: a context
    gets smaller only when its history was rewritten, and then they are gone.
    Gone is said as ``None``: who reads it lets them go too. A program that
    never named any has no such field."""
    if not isinstance(before, dict) or "breakdown" not in before:
        return reading
    split = before["breakdown"]
    counted = _counted(split)
    if counted is None or counted > reading["used"]:
        return {**reading, "breakdown": None}
    if before.get("size") != reading["size"]:
        split = {**split, "reserve": None}  # it was a share of the other window
    return {**reading, "breakdown": split}


def without_parts(reading: dict | None) -> dict | None:
    return {**reading, "breakdown": None} if reading and "breakdown" in reading else reading


def _parse_int(value: str) -> int | None:
    try:
        return int(re.sub(r"[.,_]", "", value))
    except ValueError:
        return None


def read_context_parts(text: str, used: int | None) -> dict | None:
    if not isinstance(text, str) or len(text) > _MAX_CHARS:
        return None
    lines = _ANSI_RE.sub("", text).splitlines()
    if not lines:
        return None
    head = _SIZE_RE.match(lines[0].strip())
    if head is None:
        return None
    size = _parse_int(head.group(1))
    if size is None:
        return None
    parts = []
    total = 0
    reserve = 0
    free = None
    for raw in lines[1:]:
        if not raw.strip():
            continue
        match = _PART_RE.match(raw)
        if match is None:
            return None
        label = match.group("label").strip()
        tokens = _parse_int(match.group("tokens"))
        if tokens is None:
            return None
        if label == _RESERVE_LABEL:
            reserve = tokens
        elif label == _FREE_LABEL:
            free = tokens
        else:
            parts.append({
                "id": _IDS.get(label, "other"),
                "label": label,
                "tokens": tokens,
            })
            total += tokens
    if not parts:
        return None
    if used is not None and total != used:
        return None
    if free is not None and abs(total + reserve + free - size) > 1:
        return None
    return {
        "size": size,
        "used": total,
        "parts": parts,
        "reserve": reserve,
        "free": free,
    }
