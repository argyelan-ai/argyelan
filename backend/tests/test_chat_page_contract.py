"""The chat page against the real routes.

The page's own functions (api.ts, chatCore/transport.ts, draftTransport.ts,
project.ts, computer.ts) and these routes are tied together by one recorded
file: the frontend test sends every request through the page and compares it
with the file, this test replays the same requests on the real FastAPI app and
compares status, answer and refusal word. A field renamed, a body the server
refuses or a reason the page does not know turns one of the two red.

    MC_RECORD=1 pytest tests/test_chat_page_contract.py    # write it anew

All ids, names and texts are invented.
"""
from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import pytest
from app.auth import create_access_token
from app.config import settings
from app.models.agent import Agent
from app.models.chat_place import ChatPlace
from app.models.chat_record import Chat
from app.models.runtime import Runtime
from app.models.user import User
from app.services import chat_record, project_base
from sqlmodel import select
from tests.place_fakes import MODEL_ID
from tests.project_kit import hub, make_repo, with_hub
from tests.test_chat_core_write import _db
from tests.test_chat_place_send import make_rig

RECORDED = Path(__file__).resolve().parents[2] / "frontend-v2/src/lib/__tests__/recorded/chat.json"
UTC = timezone.utc
NOW = datetime(2026, 12, 23, 15, 0, tzinfo=UTC)
BASE = "/api/v1/chat-record/chats"
LIST = "/api/v1/chat-projects"

USER_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
AGENT_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")
NO_PC_AGENT_ID = uuid.UUID("33333333-3333-4333-8333-333333333333")
RUNTIME_ID = uuid.UUID("44444444-4444-4444-8444-444444444444")
WEBSITE_ID = uuid.UUID("55555555-5555-4555-8555-555555555555")
HANDBOOK_ID = uuid.UUID("66666666-6666-4666-8666-666666666666")
UNKNOWN_ID = uuid.UUID("77777777-7777-4777-8777-777777777777")
DEFAULT_CHAT_ID = uuid.UUID("88888888-8888-4888-8888-888888888888")
CHAT_PLAIN_ID = uuid.UUID("99999999-9999-4999-8999-999999999999")
CHAT_MAIN_ID = uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
CHAT_BRANCH_ID = uuid.UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
CHAT_NO_PC_ID = uuid.UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc")
CHAT_FETCH_ID = uuid.UUID("dddddddd-dddd-4ddd-8ddd-dddddddddddd")
CHAT_REFUSE_ID = uuid.UUID("eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee")
MSG_BASIC = "00000000-0000-4000-8000-000000000001"
MSG_QUEUE = "00000000-0000-4000-8000-000000000002"
MSG_STEER = "00000000-0000-4000-8000-000000000003"
MSG_AFTER_OFF = "00000000-0000-4000-8000-000000000006"
STOP_ID = "00000000-0000-4000-8000-000000000004"
STOP_ID_2 = "00000000-0000-4000-8000-000000000005"
KEY = "req:el-0123456789ab"
ENCODED_KEY = quote(KEY, safe="")


@pytest.fixture
async def rig(tmp_path, monkeypatch, make_agent, client, fake_redis):
    rig = await make_rig(tmp_path, monkeypatch, make_agent, client, redis=fake_redis)
    monkeypatch.setattr(settings, "chat_projects", True)
    rig.hub, rig.redis = hub(tmp_path, monkeypatch), fake_redis
    rig.hub.make("acme/website", {"README.md": "one"})
    rig.hub.make("acme/website", {"new.txt": "n"}, branch="redesign")
    rig.hub.make("acme/handbook", {"book.md": "b"}, public=True)
    with_hub(rig.manager, rig.hub, tmp_path)
    await make_repo("acme/website", id=WEBSITE_ID)
    await make_repo("acme/handbook", id=HANDBOOK_ID)
    # Fixed branch dates keep the list order and the recorded file stable.
    rig.hub.said["acme/website"] = project_base.Said(
        main="main", public=False, kb=10,
        branches=[{"name": "main", "at": "2030-01-02T01:04:05+00:00"},
                  {"name": "redesign", "at": "2030-01-03T01:04:05+00:00"}])
    rig.hub.said["acme/handbook"] = project_base.Said(
        main="main", public=True, kb=10,
        branches=[{"name": "main", "at": "2030-01-02T01:04:04+00:00"}])

    async with _db() as s:
        s.add(User(id=USER_ID, email="contract@example.invalid", name="Contract", role="admin", is_active=True))
        s.add(Runtime(id=RUNTIME_ID, slug="rt-contract", display_name="Local model",
                      runtime_type="openai_compatible", endpoint="http://192.0.2.10:8000/v1",
                      model_identifier=MODEL_ID, enabled=True))
        s.add(Agent(id=AGENT_ID, name="Contract Omp", slug="contract-omp", harness="omp",
                    runtime_id=RUNTIME_ID, agent_runtime="cli-bridge"))
        s.add(Agent(id=NO_PC_AGENT_ID, name="Contract NoPc", slug="contract-no-pc", harness="omp",
                    agent_runtime="cli-bridge"))
        s.add(Chat(id=DEFAULT_CHAT_ID, title="Contract Omp", harness="omp", runtime_id=RUNTIME_ID,
                   legacy_agent_id=AGENT_ID, agent_default=True, next_seq=1, pinned=False,
                   created_at=NOW - timedelta(days=1)))
        extra = await s.get(Chat, rig.chat.id)
        if extra is not None:
            await s.delete(extra)
        await s.commit()

    rig.auth = {"Authorization": f"Bearer {create_access_token(str(USER_ID), 'admin')}"}
    rig.settled = rig.manager.projects.settled
    return rig


async def test_the_page_s_requests_get_the_recorded_answers(rig, monkeypatch):
    ticks = iter(range(1_000))

    def tick():
        return NOW + timedelta(seconds=next(ticks))

    monkeypatch.setattr(chat_record, "utcnow", tick)
    got = {}

    async def ask(name, method, path, body=None):
        r = await rig.client.request(method, path, json=body, headers=rig.auth)
        got[name] = {
            "method": method, "path": path, "body": body,
            "status": r.status_code,
            "answer": r.json() if r.content else None,
        }
        return r

    async def settled():
        await rig.settled()

    await ask("list_projects", "GET", LIST)
    await ask("create_chat_plain", "POST", BASE,
              {"agentId": str(AGENT_ID), "core": True, "id": str(CHAT_PLAIN_ID)})
    await ask("create_chat_project_main", "POST", BASE,
              {"agentId": str(AGENT_ID), "core": True, "id": str(CHAT_MAIN_ID),
               "project": {"id": str(WEBSITE_ID), "branch": "main"}})
    await settled()
    await ask("create_chat_project_branch", "POST", BASE,
              {"agentId": str(AGENT_ID), "core": True, "id": str(CHAT_BRANCH_ID),
               "project": {"id": str(WEBSITE_ID), "branch": "redesign"}})
    await settled()
    await ask("create_chat_no_computer", "POST", BASE,
              {"agentId": str(AGENT_ID), "id": str(CHAT_NO_PC_ID)})
    await ask("list_chats", "GET", BASE)

    await ask("send_message", "POST", f"{BASE}/{CHAT_PLAIN_ID}/messages",
              {"messageId": MSG_BASIC, "text": "hello there", "attachments": []})
    rig.daemon.busy = True
    await ask("send_queue", "POST", f"{BASE}/{CHAT_PLAIN_ID}/messages",
              {"messageId": MSG_QUEUE, "text": "wait for me", "attachments": [], "deliver": "queue"})
    await ask("send_steer", "POST", f"{BASE}/{CHAT_PLAIN_ID}/messages",
              {"messageId": MSG_STEER, "text": "read this now", "attachments": [], "deliver": "steer"})
    await ask("take_back", "DELETE", f"{BASE}/{CHAT_PLAIN_ID}/messages/{MSG_QUEUE}")
    await ask("stop_with_list", "POST", f"{BASE}/{CHAT_PLAIN_ID}/cancel",
              {"takeBack": [MSG_STEER], "stopId": STOP_ID})
    await ask("stop_without_list", "POST", f"{BASE}/{CHAT_PLAIN_ID}/cancel",
              {"stopId": STOP_ID_2})
    rig.daemon.busy = False
    await ask("answer_request", "POST",
              f"{BASE}/{CHAT_PLAIN_ID}/requests/{ENCODED_KEY}/answer",
              {"action": "decline"})

    # The handbook was never fetched: without GitHub there is no earlier state
    # to begin from (the website would have one, and its chat a copy).
    rig.hub.down = True
    await ask("create_chat_project_unreachable", "POST", BASE,
              {"agentId": str(AGENT_ID), "core": True, "id": str(CHAT_FETCH_ID),
               "project": {"id": str(HANDBOOK_ID), "branch": "main"}})
    await settled()
    async with _db() as s:
        copies = {c.id: p.copy_state for c, p in (await s.exec(
            select(Chat, ChatPlace).where(Chat.place_id == ChatPlace.id, ChatPlace.copy_state.is_not(None)))).all()}
    assert copies == {CHAT_MAIN_ID: "ready", CHAT_BRANCH_ID: "ready", CHAT_FETCH_ID: "unreachable"}
    await ask("fetch_project_copy", "POST", f"{BASE}/{CHAT_FETCH_ID}/project/fetch")
    await settled()
    rig.hub.down = False
    await ask("change_project_branch_unknown", "PUT", f"{BASE}/{CHAT_FETCH_ID}/project",
              {"project": {"id": str(WEBSITE_ID), "branch": "nope"}})

    await ask("computer_github_on", "POST", f"{BASE}/{CHAT_PLAIN_ID}/computer/github",
              {"on": True})
    await ask("computer_github_off", "POST", f"{BASE}/{CHAT_PLAIN_ID}/computer/github",
              {"on": False})
    await ask("computer_off", "POST", f"{BASE}/{CHAT_PLAIN_ID}/computer/off")
    await ask("computer_on_by_send", "POST", f"{BASE}/{CHAT_PLAIN_ID}/messages",
              {"messageId": MSG_AFTER_OFF, "text": "wake up", "attachments": []})
    await ask("rename", "PATCH", f"{BASE}/{CHAT_PLAIN_ID}", {"title": "Renamed chat"})
    await ask("archive", "PATCH", f"{BASE}/{CHAT_PLAIN_ID}", {"archived": True})

    await ask("refuse_project_unknown_create", "POST", BASE,
              {"agentId": str(AGENT_ID), "core": True, "id": str(CHAT_REFUSE_ID),
               "project": {"id": str(UNKNOWN_ID), "branch": "main"}})
    await ask("refuse_branch_unknown_create", "POST", BASE,
              {"agentId": str(AGENT_ID), "core": True, "id": str(CHAT_REFUSE_ID),
               "project": {"id": str(WEBSITE_ID), "branch": "mc/secret"}})
    settings.chat_projects = False
    try:
        await ask("refuse_projects_off_create", "POST", BASE,
                  {"agentId": str(AGENT_ID), "core": True, "id": str(CHAT_REFUSE_ID),
                   "project": {"id": str(WEBSITE_ID), "branch": "main"}})
        await ask("refuse_projects_off_list", "GET", LIST)
    finally:
        settings.chat_projects = True
    await ask("refuse_no_computer_create", "POST", BASE,
              {"agentId": str(NO_PC_AGENT_ID), "core": True, "id": str(CHAT_REFUSE_ID),
               "project": {"id": str(WEBSITE_ID), "branch": "main"}})
    await ask("refuse_no_computer_computer_off", "POST", f"{BASE}/{CHAT_NO_PC_ID}/computer/off")
    await ask("refuse_project_no_github", "POST", f"{BASE}/{CHAT_MAIN_ID}/computer/github",
              {"on": True})

    for name, step in got.items():
        if step["status"] >= 400:
            assert step["answer"]["detail"]["reason"], (name, step)

    # The server's reasons are all diagnosed; the frontend test compares the
    # word the page makes of each with the reason recorded here.
    reasons = {s["answer"]["detail"]["reason"] for s in got.values() if s["status"] >= 400}
    assert reasons == {"project_unknown", "branch_unknown", "projects_off", "no_computer", "project_no_github"}

    if os.environ.get("MC_RECORD"):
        RECORDED.parent.mkdir(parents=True, exist_ok=True)
        RECORDED.write_text(json.dumps(got, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    assert got == json.loads(RECORDED.read_text(encoding="utf-8")), "record anew: MC_RECORD=1"
