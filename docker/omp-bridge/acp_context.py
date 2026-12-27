"""Parse omp context reports into exact token parts or nothing."""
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
    "System prompt": "system_prompt",
    "System tools": "system_tools",
    "System context": "system_context",
    "Skills": "skills",
    "Messages": "messages",
}
_RESERVE_LABEL = "Auto-compact buf"
_FREE_LABEL = "Free"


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
