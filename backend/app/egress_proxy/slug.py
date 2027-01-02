"""The device-name form on the guard's door: one path segment of
``[A-Za-z0-9_-]{1,64}`` (ADR-114 §5, ADR-129).

Lives inside the guard package so the guard imports nothing from the app;
``app.device_names`` imports the same pattern from here.
"""
from __future__ import annotations

import re

SLUG_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
