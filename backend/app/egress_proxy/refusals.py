"""Allow-listed JSON refusals from MC through the guard (ADR-114 §5,
ADR-129 §8, ADR-121 §8).

A profile rule may name one closed set of refusals, known in code only. For
that rule, a small JSON answer (404, 409, 422 or 503) is read strictly and
rebuilt from the guard's own constants; no byte of the answer is copied.
Unknown keys are dropped, an unknown reason or wrong status falls back to
the fixed error text. Every other answer keeps the fixed text as before.
"""
from __future__ import annotations

from dataclasses import dataclass

from app.egress_proxy.strict_json import StrictJsonError, dumps_canonical, loads_strict

MAX_REFUSAL_BODY_BYTES = 4096
MAX_REFUSAL_DEPTH = 4
WHY_VALUES = {"off": "off", "closed": "closed", "refused": "refused", "changed": "changed"}


@dataclass(frozen=True)
class RefusalSet:
    source_key: str  # ``reason`` for devices, ``code`` in the install router
    codes: tuple[tuple[str, int], ...]

    @property
    def statuses(self) -> frozenset[int]:
        return frozenset(status for _, status in self.codes)

    def canonical(self, reason: str, status: int) -> str | None:
        for code, code_status in self.codes:
            if code == reason and code_status == status:
                return code
        return None


# The codes of the four routes under /place/devices, and only those: the
# person's setup/admin codes stay out. Each with the status in the contract.
DEVICE_CODES: tuple[tuple[str, int], ...] = (
    ("devices_off", 409),
    ("device_unknown", 404),
    ("run_unknown", 404),
    ("id_conflict", 409),
    ("asked", 409),
    ("declined", 409),
    ("window_over", 409),
    ("locked", 409),
    ("busy", 409),
    ("not_ready", 409),
    ("no_key", 409),
    ("unreachable", 503),
    ("has_redaction", 422),
    ("too_long", 422),
    ("bad_request", 422),
)

# POST /agent/me/place/install: the InstallRefused codes the route maps
# (422 for the three package checks, 409 for the rest) plus places_off.
# tests/test_place_refusals.py holds them equal to the words in the services.
INSTALL_CODES: tuple[tuple[str, int], ...] = (
    ("places_off", 409),
    ("bad_name", 422),
    ("too_many", 422),
    ("none", 422),
    ("install_running", 409),
    ("place_not_on", 409),
    ("status_unreachable", 409),
    ("host_disk_low", 409),
    ("docker_disk_low", 409),
    ("layer_over_limit", 409),
    ("disk_unknown", 409),
    ("ended", 409),
)

REFUSAL_SETS: dict[str, RefusalSet] = {
    "mc.place_devices": RefusalSet("reason", DEVICE_CODES),
    "mc.place_install": RefusalSet("code", INSTALL_CODES),
}


def build_refusal(set_name: str, status: int, raw: bytes) -> bytes | None:
    """The rebuilt refusal body, or ``None`` when the fixed text must stay."""
    spec = REFUSAL_SETS.get(set_name)
    if spec is None or status not in spec.statuses or len(raw) > MAX_REFUSAL_BODY_BYTES:
        return None
    try:
        doc = loads_strict(raw, max_depth=MAX_REFUSAL_DEPTH)
    except StrictJsonError:
        return None
    if not isinstance(doc, dict):
        return None
    detail = doc.get("detail")
    if not isinstance(detail, dict):
        return None
    raw_reason = detail.get(spec.source_key)
    if not isinstance(raw_reason, str):
        return None
    reason = spec.canonical(raw_reason, status)
    if reason is None:
        return None
    out_detail: dict[str, object] = {"reason": reason}
    if reason == "unreachable":
        why = detail.get("why")
        canonical_why = WHY_VALUES.get(why) if isinstance(why, str) else None
        if canonical_why is not None:
            out_detail["why"] = canonical_why
    if reason == "window_over":
        asked = detail.get("asked")
        if asked is True:
            out_detail["asked"] = True
        elif asked is False:
            out_detail["asked"] = False
    return dumps_canonical({"detail": out_detail})
