"""The switch of "devices a chat may use" (ADR-129) is off, and both services
pass it on: one without the line would stay off when the operator switches it on."""
from __future__ import annotations

import yaml

from tests.test_places_migration_0246 import REPO_ROOT


def test_chat_devices_is_off_and_both_services_pass_it_on():
    from app.config import settings

    assert type(settings).model_fields["chat_devices"].default is False
    assert "CHAT_DEVICES=false" in (REPO_ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    for service in ("backend", "mc-worker"):
        assert compose["services"][service]["environment"].get("CHAT_DEVICES") == "${CHAT_DEVICES:-false}", service
