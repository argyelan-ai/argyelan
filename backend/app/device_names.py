"""Device names: the one form the door and device setup agree on.

A path segment on the door to MC carries ``[A-Za-z0-9_-]{1,64}`` (ADR-114).
That pattern is the single truth here, imported by ``egress_proxy.profile``
and by device setup. A generated device slug is lowercase ASCII in the same
form: accented letters become plain ones (German umlauts as ``ae``/``oe``/
``ue``), anything else becomes a dash, and an empty result falls back to
``device``.
"""
from __future__ import annotations

import re
import unicodedata

#: Shared by the egress profile's path parameters and device setup.
SLUG_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")

# German umlauts are spelled out (ae/oe/ue), sharp s -> ss; common Latin
# letters without a canonical decomposition (o-slash, ae, oe, l-stroke, ...)
# are mapped as well.
_SPECIAL = {
    "\u00e4": "ae", "\u00f6": "oe", "\u00fc": "ue", "\u00df": "ss",
    "\u00e6": "ae", "\u0153": "oe", "\u00f8": "o", "\u0142": "l",
    "\u0111": "d", "\u00f0": "d", "\u00fe": "th", "\u0127": "h",
    "\u014b": "n", "\u0131": "i",
}


def valid_slug(slug: object) -> bool:
    return isinstance(slug, str) and SLUG_RE.fullmatch(slug) is not None


def device_slug(name: object) -> str:
    """A safe, lowercase ASCII slug in the door's form; never empty."""
    text = str(name or "").lower()
    for source, target in _SPECIAL.items():
        text = text.replace(source, target)
    text = "".join(c for c in unicodedata.normalize("NFKD", text)
                   if not unicodedata.combining(c))
    out: list[str] = []
    for char in text:
        if "a" <= char <= "z" or "0" <= char <= "9" or char in "_-":
            out.append(char)
        else:
            out.append("-")
    slug = re.sub(r"-+", "-", "".join(out)).strip("-")
    return slug[:64] or "device"
