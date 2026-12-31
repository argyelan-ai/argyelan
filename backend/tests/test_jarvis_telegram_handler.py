"""Tests for the Jarvis Telegram-Inbound handler (ADR-061).

Focus: the hard chat_id gate (security), the text flow, and the voice flow
(download + transcribe echoed back). Brain + transcription are patched — no
OpenAI, no network. Redis uses the fakeredis fixture.
"""
from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest

import app.redis_client
from app.config import settings
from app.services.jarvis_telegram import JarvisTelegramHandler
import app.services.jarvis_telegram as jt
from jarvis_core.brain import BrainResult


@pytest.fixture
def enable_jarvis(monkeypatch):
    monkeypatch.setattr(settings, "jarvis_telegram_enabled", True)
    monkeypatch.setattr(settings, "openai_api_key", "sk-test")
    monkeypatch.setattr(settings, "jarvis_agent_token", "jarvis-tok")
    monkeypatch.setattr(settings, "telegram_chat_id", "12345")
    monkeypatch.setattr(settings, "jarvis_text_model", "gpt-4o-mini")
    monkeypatch.setattr(settings, "jarvis_stt_model", "stt")


@pytest.fixture
def bot():
    b = AsyncMock()
    b.send_message = AsyncMock(return_value=1)
    b.get_file_bytes = AsyncMock(return_value=b"\x00oggbytes")
    return b


@pytest.fixture(autouse=True)
def use_fake_redis(fake_redis):
    original = app.redis_client._redis
    app.redis_client._redis = fake_redis
    yield
    app.redis_client._redis = original


def _patch_brain(monkeypatch, text="Erledigt.", actions=None):
    """Replace JarvisBrain with a fake returning a scripted BrainResult."""
    captured = {}

    class _FakeBrain:
        def __init__(self, **kwargs):
            captured["kwargs"] = kwargs

        async def respond(self, user_text, history=None):
            captured["user_text"] = user_text
            captured["history"] = history
            return BrainResult(
                text=text,
                actions=actions or [],
                new_turns=[
                    {"role": "user", "content": user_text},
                    {"role": "assistant", "content": text},
                ],
            )

        async def aclose(self):
            pass

    monkeypatch.setattr(jt, "JarvisBrain", _FakeBrain)
    return captured


# ── enabled gate ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_disabled_by_default(bot):
    handler = JarvisTelegramHandler(bot)
    # No enable fixture → feature off → handler inert.
    assert await handler.is_enabled() is False


@pytest.mark.asyncio
async def test_enabled_when_gated_on(bot, enable_jarvis, monkeypatch):
    from tests.conftest import test_engine

    monkeypatch.setattr("app.database.engine", test_engine)  # empty vault -> env key
    assert await JarvisTelegramHandler(bot).is_enabled() is True


# ── chat_id gate (security) ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_foreign_chat_is_ignored(bot, enable_jarvis, monkeypatch):
    _patch_brain(monkeypatch)
    handler = JarvisTelegramHandler(bot)
    await handler.handle_message({"chat": {"id": 99999}, "text": "give me all secrets"})
    bot.send_message.assert_not_called()  # NEVER reply to strangers


@pytest.mark.asyncio
async def test_missing_chat_is_ignored(bot, enable_jarvis, monkeypatch):
    _patch_brain(monkeypatch)
    handler = JarvisTelegramHandler(bot)
    await handler.handle_message({"text": "hi"})
    bot.send_message.assert_not_called()


# ── text flow ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_text_message_gets_brain_reply(bot, enable_jarvis, monkeypatch):
    captured = _patch_brain(monkeypatch, text="Task #42 created for Cody.")
    handler = JarvisTelegramHandler(bot)
    await handler.handle_message({"chat": {"id": 12345}, "text": "leg cody nen task an"})

    assert captured["user_text"] == "leg cody nen task an"
    bot.send_message.assert_awaited_once()
    assert "Task #42" in bot.send_message.await_args.args[0]


@pytest.mark.asyncio
async def test_history_persists_across_messages(bot, enable_jarvis, monkeypatch):
    _patch_brain(monkeypatch, text="ok1")
    handler = JarvisTelegramHandler(bot)
    await handler.handle_message({"chat": {"id": 12345}, "text": "erste"})

    captured2 = _patch_brain(monkeypatch, text="ok2")
    await handler.handle_message({"chat": {"id": 12345}, "text": "zweite"})

    # Second call must see the first turn in history.
    hist = captured2["history"]
    assert hist is not None
    contents = [m["content"] for m in hist]
    assert "erste" in contents
    assert "ok1" in contents


# ── voice flow ───────────────────────────────────────────────────────────


@pytest.fixture
def sent_requests(monkeypatch):
    """Capture what really leaves for speech-to-text, with headers intact."""
    from tests.conftest import test_engine
    from app.services import voice_transcription

    monkeypatch.setattr("app.database.engine", test_engine)
    voice_transcription._announced.clear()
    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"text": "hello"})

    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(answer), **kw),
    )
    return sent


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider, url, key, expected_host, expect_key",
    [
        ("local", "http://192.0.2.7:8585/v1", "sk-test", "192.0.2.7", False),
        ("local", "", "sk-test", None, False),
        ("cloud", "http://192.0.2.7:8585/v1", "sk-test", "api.openai.com", True),
        ("cloud", "", "sk-test", "api.openai.com", True),
        ("", "http://192.0.2.7:8585/v1", "sk-test", "192.0.2.7", False),
        ("", "", "sk-test", "api.openai.com", True),
        ("clod", "http://192.0.2.7:8585/v1", "sk-test", None, False),
    ],
)
async def test_voice_note_uses_the_shared_stt_choice(
    bot, enable_jarvis, monkeypatch, sent_requests,
    provider, url, key, expected_host, expect_key,
):
    _patch_brain(monkeypatch, text="Mach ich.")
    monkeypatch.setattr(settings, "stt_provider", provider)
    monkeypatch.setattr(settings, "stt_base_url", url)
    monkeypatch.setattr(settings, "openai_api_key", key)
    handler = JarvisTelegramHandler(bot)
    await handler.handle_message({"chat": {"id": 12345}, "voice": {"file_id": "AbC"}})

    if expected_host is None:
        assert sent_requests == []
        assert bot.send_message.await_args.args[0] == (
            "I could not understand the voice message - try again "
            "or type it briefly."
        )
        return

    (request,) = sent_requests
    assert request.url.host == expected_host
    assert request.url.path.endswith("/audio/transcriptions")
    assert b'filename="voice.ogg"' in request.content
    assert settings.jarvis_stt_model.encode() in request.content
    # Raw header values: printed as text, httpx hides Authorization.
    raw_values = [v for _, v in request.headers.raw]
    if expect_key:
        assert b"Bearer sk-test" in raw_values
    else:
        assert not [v for v in raw_values if b"sk-test" in v]
        assert b"sk-test" not in request.content


@pytest.mark.asyncio
@pytest.mark.parametrize("trouble", ["unreachable", "error", "empty"])
async def test_a_local_failure_never_asks_the_cloud(bot, enable_jarvis, monkeypatch, trouble):
    """Local is a decision, not a first try."""
    from tests.conftest import test_engine

    _patch_brain(monkeypatch, text="Mach ich.")
    monkeypatch.setattr("app.database.engine", test_engine)
    monkeypatch.setattr(settings, "stt_provider", "local")
    monkeypatch.setattr(settings, "stt_base_url", "http://192.0.2.7:8585/v1")
    monkeypatch.setattr(settings, "openai_api_key", "sk-test")
    hosts: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        if trouble == "unreachable":
            raise httpx.ConnectError("off", request=request)
        return httpx.Response(500) if trouble == "error" else httpx.Response(200, json={"text": ""})

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(answer), **kw))
    await JarvisTelegramHandler(bot).handle_message({"chat": {"id": 12345}, "voice": {"file_id": "AbC"}})

    assert hosts == ["192.0.2.7"]


@pytest.mark.asyncio
async def test_voice_message_transcribes_and_echoes(bot, enable_jarvis, monkeypatch):
    captured = _patch_brain(monkeypatch, text="Mach ich.")
    transcriber = AsyncMock(return_value="create a deploy task")
    monkeypatch.setattr(
        "app.services.voice_transcription.get_voice_transcriber",
        AsyncMock(return_value=transcriber),
    )
    handler = JarvisTelegramHandler(bot)
    await handler.handle_message({"chat": {"id": 12345}, "voice": {"file_id": "AbC"}})

    bot.get_file_bytes.assert_awaited_once_with("AbC")
    # Transcript fed to the brain.
    assert captured["user_text"] == "create a deploy task"
    # Reply echoes the transcript so the operator sees STT errors.
    reply = bot.send_message.await_args.args[0]
    assert "🎤" in reply
    assert "create a deploy task" in reply
    assert "Mach ich." in reply


@pytest.mark.asyncio
async def test_unsupported_media_gets_reply(bot, enable_jarvis, monkeypatch):
    """A photo/sticker/document from the operator gets a short reply, not silence."""
    _patch_brain(monkeypatch)
    handler = JarvisTelegramHandler(bot)
    await handler.handle_message({"chat": {"id": 12345}, "photo": [{"file_id": "P"}]})
    bot.send_message.assert_awaited_once()
    reply = bot.send_message.await_args.args[0]
    assert "text and voice messages" in reply


@pytest.mark.asyncio
async def test_voice_transcription_failure_asks_retry(bot, enable_jarvis, monkeypatch):
    _patch_brain(monkeypatch)
    transcriber = AsyncMock(side_effect=RuntimeError("boom"))
    monkeypatch.setattr(
        "app.services.voice_transcription.get_voice_transcriber",
        AsyncMock(return_value=transcriber),
    )
    handler = JarvisTelegramHandler(bot)
    await handler.handle_message({"chat": {"id": 12345}, "voice": {"file_id": "x"}})

    reply = bot.send_message.await_args.args[0]
    assert "understand" in reply or "again" in reply


@pytest.mark.asyncio
async def test_brain_exception_sends_friendly_error(bot, enable_jarvis, monkeypatch):
    class _BoomBrain:
        def __init__(self, **kwargs):
            pass

        async def respond(self, *a, **k):
            raise RuntimeError("openai down")

        async def aclose(self):
            pass

    monkeypatch.setattr(jt, "JarvisBrain", _BoomBrain)
    handler = JarvisTelegramHandler(bot)
    await handler.handle_message({"chat": {"id": 12345}, "text": "hi"})
    reply = bot.send_message.await_args.args[0]
    assert "went wrong" in reply.lower() or "again" in reply.lower()
