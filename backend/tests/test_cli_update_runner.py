"""CLI tool update orchestration (CLI-Tool-Updates, Task 6).

Covers the phase machine (manifest → build → recreate → done), manifest
rollback on failure, the double-start lock, unknown-tool guard, the omp TOFU
SHA path, and German bridge-unreachable messaging. httpx is driven with a
MockTransport (respx is not available); propagation is mocked.
"""
import json
import logging
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlmodel import select

from app.models.activity import ActivityEvent
from app.redis_client import RedisKeys
from app.services import cli_update_runner as runner
from app.services import cli_versions
from app.services import sse as sse_mod

pytestmark = pytest.mark.asyncio


# ── helpers ───────────────────────────────────────────────────────────────

def _fake_get_redis(fake_redis):
    async def _get():
        return fake_redis
    return _get


class FakeManifest:
    """In-memory stand-in for cli_versions manifest read/bump/restore."""

    def __init__(self, data: dict):
        self.data = {k: dict(v) for k, v in data.items()}

    def read(self) -> dict:
        return {k: dict(v) for k, v in self.data.items()}

    def bump(self, tool: str, version: str, sha256=None, sha256_amd64=None) -> dict:
        old = self.data.get(tool, {})
        entry: dict = {"version": version}
        if sha256 is not None:
            entry["sha256"] = sha256
        if sha256_amd64 is not None:
            entry["sha256_amd64"] = sha256_amd64
        self.data[tool] = entry
        return dict(old)

    def restore(self, tool: str, entry: dict) -> None:
        if entry:
            self.data[tool] = dict(entry)
        else:
            self.data.pop(tool, None)


def _mock_transport(handler):
    """Wrap a request→Response handler in a patched runner._client."""
    transport = httpx.MockTransport(handler)

    def _client(timeout: float = 30.0):
        return httpx.AsyncClient(
            base_url="http://bridge.local", transport=transport, timeout=timeout
        )

    return _client


@asynccontextmanager
async def _harness(
    fake_redis,
    *,
    manifest: FakeManifest,
    latest: dict,
    handler,
    phases: list | None = None,
    mark: AsyncMock | None = None,
    read_override=None,
):
    """Patch out redis, manifest, upstream, bridge, propagation and sleep for a
    run_update call. Records phase order into ``phases`` if provided.

    ``mark`` overrides the mark_agents_for_recreate mock (e.g. to raise).
    ``read_override`` replaces read_manifest (e.g. to raise before the try)."""
    if mark is None:
        mark = AsyncMock(return_value=1)
    recreate = AsyncMock(return_value=None)
    read_fn = read_override if read_override is not None else manifest.read

    orig_write = runner._write_progress

    async def _spy_write(redis, phase, *a, **k):
        if phases is not None:
            phases.append(phase)
        return await orig_write(redis, phase, *a, **k)

    async def _fetch_latest(tool):
        return dict(latest)

    with patch.object(runner, "get_redis", _fake_get_redis(fake_redis)), \
            patch.object(sse_mod, "get_redis", _fake_get_redis(fake_redis)), \
            patch.object(runner, "read_manifest", read_fn), \
            patch.object(runner, "bump_manifest", manifest.bump), \
            patch.object(runner, "restore_manifest_entry", manifest.restore), \
            patch.object(runner, "fetch_latest", _fetch_latest), \
            patch.object(runner, "mark_agents_for_recreate", mark), \
            patch.object(runner, "recreate_pending_agents", recreate), \
            patch.object(runner, "_client", _mock_transport(handler)), \
            patch.object(runner, "_write_progress", _spy_write), \
            patch.object(runner.asyncio, "sleep", AsyncMock()):
        yield {"mark": mark, "recreate": recreate}


async def _read_progress(fake_redis) -> dict:
    raw = await fake_redis.get(RedisKeys.cli_update_progress())
    return json.loads(raw)


async def _events(session) -> list[ActivityEvent]:
    result = await session.exec(select(ActivityEvent))
    return list(result.all())


# ── happy path (npm tool) ─────────────────────────────────────────────────

async def test_happy_path_writes_phases_and_emits(async_session, fake_redis):
    manifest = FakeManifest({"claude": {"version": "2.0.0"}})
    phases: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/agent-images/build":
            body = json.loads(request.content)
            assert body["tool"] == "claude"
            assert body["version"] == "2.1.0"
            return httpx.Response(200, json={"status": "started"})
        if request.url.path == "/agent-images/build/status":
            return httpx.Response(200, json={
                "state": "success", "tool": "claude",
                "returncode": 0, "log_tail": "done",
            })
        return httpx.Response(404)

    async with _harness(
        fake_redis, manifest=manifest,
        latest={"version": "2.1.0", "sha256": None},
        handler=handler, phases=phases,
    ) as mocks:
        await runner.run_update("claude", session=async_session)

    assert phases[0] == "manifest"
    assert "build" in phases
    assert "recreate" in phases
    assert phases[-1] == "done"

    prog = await _read_progress(fake_redis)
    assert prog["phase"] == "done"
    assert prog["from_version"] == "2.0.0"
    assert prog["to_version"] == "2.1.0"

    # manifest bumped and left in place on success
    assert manifest.data["claude"]["version"] == "2.1.0"

    mocks["mark"].assert_awaited_once()
    mocks["recreate"].assert_awaited_once()

    events = await _events(async_session)
    assert any(e.event_type == "cli.updated" for e in events)
    # lock released
    assert await fake_redis.get(RedisKeys.cli_update_lock()) is None


# ── build failure → rollback ──────────────────────────────────────────────

async def test_build_failure_rolls_back_manifest(async_session, fake_redis):
    manifest = FakeManifest({"claude": {"version": "2.0.0"}})

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/agent-images/build":
            return httpx.Response(200, json={"status": "started"})
        if request.url.path == "/agent-images/build/status":
            return httpx.Response(200, json={
                "state": "failed", "tool": "claude",
                "returncode": 1, "log_tail": "boom",
            })
        return httpx.Response(404)

    async with _harness(
        fake_redis, manifest=manifest,
        latest={"version": "2.1.0", "sha256": None},
        handler=handler,
    ) as mocks:
        await runner.run_update("claude", session=async_session)

    prog = await _read_progress(fake_redis)
    assert prog["phase"] == "failed"
    assert "returncode=1" in prog["error"]

    # manifest restored to the original entry
    assert manifest.data["claude"]["version"] == "2.0.0"
    # recreate never reached
    mocks["recreate"].assert_not_awaited()

    events = await _events(async_session)
    assert any(e.event_type == "cli.update_failed" for e in events)
    assert await fake_redis.get(RedisKeys.cli_update_lock()) is None


# ── build 409 (concurrent build) → failed + rollback ──────────────────────

async def test_build_409_fails_and_rolls_back(async_session, fake_redis):
    manifest = FakeManifest({"claude": {"version": "2.0.0"}})

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/agent-images/build":
            return httpx.Response(409, json={"error": "build already running"})
        return httpx.Response(404)

    async with _harness(
        fake_redis, manifest=manifest,
        latest={"version": "2.1.0", "sha256": None},
        handler=handler,
    ):
        await runner.run_update("claude", session=async_session)

    prog = await _read_progress(fake_redis)
    assert prog["phase"] == "failed"
    assert "409" in prog["error"]
    assert manifest.data["claude"]["version"] == "2.0.0"


# ── bridge unreachable → German message ───────────────────────────────────

async def test_bridge_unreachable_message(async_session, fake_redis):
    manifest = FakeManifest({"claude": {"version": "2.0.0"}})

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    async with _harness(
        fake_redis, manifest=manifest,
        latest={"version": "2.1.0", "sha256": None},
        handler=handler,
    ):
        await runner.run_update("claude", session=async_session)

    prog = await _read_progress(fake_redis)
    assert prog["phase"] == "failed"
    assert prog["error"] == "Host bridge not reachable — is cli-bridge.py running?"
    # bridge died during build POST → manifest was already bumped → rolled back
    assert manifest.data["claude"]["version"] == "2.0.0"


# ── omp TOFU path ─────────────────────────────────────────────────────────

async def test_omp_tofu_fetches_sha_before_bump(async_session, fake_redis):
    manifest = FakeManifest({"omp": {"version": "3.0.0", "sha256": "old"}})
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/agent-images/omp-sha256":
            return httpx.Response(
                200, json={"sha256": "abc123", "sha256_amd64": "def456"}
            )
        if request.url.path == "/agent-images/build":
            body = json.loads(request.content)
            seen["build_sha"] = body["sha256"]
            seen["build_sha_amd64"] = body["sha256_amd64"]
            return httpx.Response(200, json={"status": "started"})
        if request.url.path == "/agent-images/build/status":
            return httpx.Response(200, json={
                "state": "success", "returncode": 0, "log_tail": "ok",
            })
        return httpx.Response(404)

    async with _harness(
        fake_redis, manifest=manifest,
        latest={"version": "3.1.0", "sha256": None},
        handler=handler,
    ):
        await runner.run_update("omp", session=async_session)

    # both checksums flowed from the TOFU bridge call into the build and manifest
    assert seen["build_sha"] == "abc123"
    assert seen["build_sha_amd64"] == "def456"
    assert manifest.data["omp"] == {
        "version": "3.1.0", "sha256": "abc123", "sha256_amd64": "def456",
    }

    prog = await _read_progress(fake_redis)
    assert prog["phase"] == "done"


async def test_omp_update_writes_both_checksums_from_latest(async_session, fake_redis):
    manifest = FakeManifest({
        "omp": {"version": "3.0.0", "sha256": "old", "sha256_amd64": "old64"},
    })
    seen: dict = {}
    called: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        called.append(request.url.path)
        if request.url.path == "/agent-images/build":
            body = json.loads(request.content)
            seen["sha256"] = body["sha256"]
            seen["sha256_amd64"] = body["sha256_amd64"]
            return httpx.Response(200, json={"status": "started"})
        if request.url.path == "/agent-images/build/status":
            return httpx.Response(200, json={
                "state": "success", "returncode": 0, "log_tail": "ok",
            })
        return httpx.Response(404)

    async with _harness(
        fake_redis, manifest=manifest,
        latest={
            "version": "3.1.0",
            "sha256": "arm64sha",
            "sha256_amd64": "amd64sha",
        },
        handler=handler,
    ):
        await runner.run_update("omp", session=async_session)

    assert "/agent-images/omp-sha256" not in called
    assert seen == {"sha256": "arm64sha", "sha256_amd64": "amd64sha"}
    assert manifest.data["omp"] == {
        "version": "3.1.0", "sha256": "arm64sha", "sha256_amd64": "amd64sha",
    }


async def test_omp_missing_x64_digest_fails_before_bump(async_session, fake_redis):
    manifest = FakeManifest({
        "omp": {"version": "3.0.0", "sha256": "old", "sha256_amd64": "old64"},
    })

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/agent-images/omp-sha256":
            return httpx.Response(200, json={"sha256": "arm64sha"})
        return httpx.Response(404)

    async with _harness(
        fake_redis, manifest=manifest,
        latest={"version": "3.1.0", "sha256": None},
        handler=handler,
    ) as mocks:
        await runner.run_update("omp", session=async_session)

    prog = await _read_progress(fake_redis)
    assert prog["phase"] == "failed"
    assert "SHA256" in prog["error"]
    assert "restart" in prog["error"].lower(), prog["error"]
    assert manifest.data["omp"] == {
        "version": "3.0.0", "sha256": "old", "sha256_amd64": "old64",
    }
    mocks["mark"].assert_not_awaited()


async def test_omp_update_cached_version_uses_release_digests_without_download(
    async_session, fake_redis
):
    manifest = FakeManifest({
        "omp": {"version": "3.0.0", "sha256": "old", "sha256_amd64": "old64"},
    })
    await fake_redis.set(
        RedisKeys.cli_versions_cache(),
        json.dumps({"omp": {"latest": "3.1.0"}}),
    )
    seen: dict = {}
    called: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        called.append(request.url.path)
        if request.url.path == "/agent-images/omp-sha256":
            raise AssertionError("bridge download must not run when release digests exist")
        if request.url.path == "/agent-images/build":
            body = json.loads(request.content)
            seen["sha256"] = body["sha256"]
            seen["sha256_amd64"] = body["sha256_amd64"]
            return httpx.Response(200, json={"status": "started"})
        if request.url.path == "/agent-images/build/status":
            return httpx.Response(200, json={
                "state": "success", "returncode": 0, "log_tail": "ok",
            })
        return httpx.Response(404)

    async with _harness(
        fake_redis, manifest=manifest,
        latest={
            "version": "3.1.0",
            "sha256": "release-arm",
            "sha256_amd64": "release-x64",
        },
        handler=handler,
    ):
        await runner.run_update("omp", session=async_session)

    assert "/agent-images/omp-sha256" not in called
    assert seen == {"sha256": "release-arm", "sha256_amd64": "release-x64"}
    assert manifest.data["omp"] == {
        "version": "3.1.0",
        "sha256": "release-arm",
        "sha256_amd64": "release-x64",
    }


async def test_omp_update_downloads_when_the_release_cannot_be_asked(async_session, fake_redis):
    """GitHub's API refuses or is away: the bridge's download is the way out."""
    manifest = FakeManifest({"omp": {"version": "3.0.0", "sha256": "old", "sha256_amd64": "old64"}})
    await fake_redis.set(RedisKeys.cli_versions_cache(), json.dumps({"omp": {"latest": "3.1.0"}}))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/agent-images/omp-sha256":
            return httpx.Response(200, json={"sha256": "arm", "sha256_amd64": "x64"})
        if request.url.path == "/agent-images/build":
            return httpx.Response(200, json={"status": "started"})
        if request.url.path == "/agent-images/build/status":
            return httpx.Response(200, json={"state": "success", "returncode": 0, "log_tail": "ok"})
        return httpx.Response(404)

    async def refused(tool):
        raise httpx.ConnectError("rate limit")

    async with _harness(fake_redis, manifest=manifest, latest={}, handler=handler):
        with patch.object(runner, "fetch_latest", refused):
            await runner.run_update("omp", session=async_session)

    assert manifest.data["omp"] == {"version": "3.1.0", "sha256": "arm", "sha256_amd64": "x64"}


def _with_github_response(response: httpx.Response):
    """Route cli_versions' GitHub HTTP call to one canned response."""
    transport = httpx.MockTransport(lambda request: response)
    original = cli_versions.httpx.AsyncClient

    def fake_async_client(*args, **kwargs):
        if "transport" not in kwargs:
            kwargs["transport"] = transport
        return original(*args, **kwargs)

    return patch.object(cli_versions.httpx, "AsyncClient", fake_async_client)


async def _run_omp_with_bad_github_answer(
    async_session, fake_redis, response: httpx.Response, *, bridge_ok: bool = True
):
    manifest = FakeManifest({
        "omp": {"version": "3.0.0", "sha256": "old", "sha256_amd64": "old64"},
    })
    await fake_redis.set(
        RedisKeys.cli_versions_cache(), json.dumps({"omp": {"latest": "3.1.0"}}),
    )
    called: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        called.append(request.url.path)
        if request.url.path == "/agent-images/omp-sha256":
            if bridge_ok:
                return httpx.Response(
                    200, json={"sha256": "arm", "sha256_amd64": "x64"},
                )
            return httpx.Response(502, json={"error": "asset not found"})
        if request.url.path == "/agent-images/build":
            return httpx.Response(200, json={"status": "started"})
        if request.url.path == "/agent-images/build/status":
            return httpx.Response(200, json={
                "state": "success", "returncode": 0, "log_tail": "ok",
            })
        return httpx.Response(404)

    async with _harness(fake_redis, manifest=manifest, latest={}, handler=handler):
        with patch.object(runner, "fetch_latest", cli_versions.fetch_latest):
            with _with_github_response(response):
                await runner.run_update("omp", session=async_session)

    return manifest, called


async def test_omp_bad_github_answer_not_json_takes_bridge_path(
    async_session, fake_redis, caplog,
):
    caplog.set_level(logging.WARNING)
    manifest, called = await _run_omp_with_bad_github_answer(
        async_session, fake_redis,
        httpx.Response(200, text="<html>RAW_NOT_JSON_MARKER</html>"),
    )

    assert "/agent-images/omp-sha256" in called
    assert manifest.data["omp"] == {
        "version": "3.1.0", "sha256": "arm", "sha256_amd64": "x64",
    }
    assert "not JSON" in caplog.text
    assert "RAW_NOT_JSON_MARKER" not in caplog.text


async def test_omp_bad_github_answer_wrong_shape_takes_bridge_path(
    async_session, fake_redis, caplog,
):
    caplog.set_level(logging.WARNING)
    manifest, called = await _run_omp_with_bad_github_answer(
        async_session, fake_redis,
        httpx.Response(200, json={"message": "RAW_WRONG_SHAPE_MARKER"}),
    )

    assert "/agent-images/omp-sha256" in called
    assert manifest.data["omp"] == {
        "version": "3.1.0", "sha256": "arm", "sha256_amd64": "x64",
    }
    assert "unexpected shape" in caplog.text
    assert "RAW_WRONG_SHAPE_MARKER" not in caplog.text


async def test_omp_bad_github_answer_empty_list_takes_bridge_path(
    async_session, fake_redis, caplog,
):
    caplog.set_level(logging.WARNING)
    manifest, called = await _run_omp_with_bad_github_answer(
        async_session, fake_redis, httpx.Response(200, json=[]),
    )

    assert "/agent-images/omp-sha256" in called
    assert manifest.data["omp"] == {
        "version": "3.1.0", "sha256": "arm", "sha256_amd64": "x64",
    }
    assert "empty list" in caplog.text


async def test_omp_bad_github_answer_rate_limit_200_takes_bridge_path(
    async_session, fake_redis, caplog,
):
    caplog.set_level(logging.WARNING)
    manifest, called = await _run_omp_with_bad_github_answer(
        async_session, fake_redis,
        httpx.Response(200, text="API rate limit exceeded RAW_RATE_200_MARKER"),
    )

    assert "/agent-images/omp-sha256" in called
    assert manifest.data["omp"] == {
        "version": "3.1.0", "sha256": "arm", "sha256_amd64": "x64",
    }
    assert "rate limit" in caplog.text.lower()
    assert "RAW_RATE_200_MARKER" not in caplog.text


async def test_omp_bad_github_answer_rate_limit_403_takes_bridge_path(
    async_session, fake_redis, caplog,
):
    caplog.set_level(logging.WARNING)
    manifest, called = await _run_omp_with_bad_github_answer(
        async_session, fake_redis,
        httpx.Response(403, text="API rate limit exceeded RAW_RATE_403_MARKER"),
    )

    assert "/agent-images/omp-sha256" in called
    assert manifest.data["omp"] == {
        "version": "3.1.0", "sha256": "arm", "sha256_amd64": "x64",
    }
    assert "rate limit" in caplog.text.lower()
    assert "RAW_RATE_403_MARKER" not in caplog.text


@pytest.mark.parametrize("digest", ["sha256:dead", "sha256:<b>x</b>", "sha256:" + "g" * 64, "md5:" + "a" * 64])
async def test_omp_a_digest_that_is_no_sha256_takes_bridge_path(digest, async_session, fake_redis):
    manifest, called = await _run_omp_with_bad_github_answer(
        async_session, fake_redis,
        httpx.Response(200, json={"tag_name": "v3.1.0", "assets": [
            {"name": "omp-linux-arm64", "digest": digest}, {"name": "omp-linux-x64", "digest": digest},
        ]}),
    )
    assert "/agent-images/omp-sha256" in called
    assert manifest.data["omp"] == {"version": "3.1.0", "sha256": "arm", "sha256_amd64": "x64"}


async def test_omp_refused_by_github_without_a_limit_hint_hides_the_raw_answer(
    async_session, fake_redis, caplog,
):
    caplog.set_level(logging.WARNING)
    await _run_omp_with_bad_github_answer(
        async_session, fake_redis, httpx.Response(403, text="RAW_403_MARKER"), bridge_ok=False,
    )
    prog = await _read_progress(fake_redis)
    assert "HTTP 403" in prog["error"]
    assert "RAW_403_MARKER" not in prog["error"] + caplog.text


async def test_omp_bad_github_answer_bridge_failure_reports_problem_without_raw(
    async_session, fake_redis,
):
    await _run_omp_with_bad_github_answer(
        async_session, fake_redis,
        httpx.Response(200, text="<html>RAW_SECRET_RESPONSE_MARKER</html>"),
        bridge_ok=False,
    )

    prog = await _read_progress(fake_redis)
    assert prog["phase"] == "failed"
    assert "not JSON" in prog["error"]
    assert "RAW_SECRET_RESPONSE_MARKER" not in prog["error"]


async def test_omp_update_ignores_release_digests_of_another_version(
    async_session, fake_redis
):
    manifest = FakeManifest({
        "omp": {"version": "3.0.0", "sha256": "old", "sha256_amd64": "old64"},
    })
    await fake_redis.set(
        RedisKeys.cli_versions_cache(),
        json.dumps({"omp": {"latest": "3.1.0"}}),
    )
    bridge_versions: list[str] = []
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/agent-images/omp-sha256":
            bridge_versions.append(json.loads(request.content)["version"])
            return httpx.Response(
                200, json={"sha256": "target-arm", "sha256_amd64": "target-x64"}
            )
        if request.url.path == "/agent-images/build":
            body = json.loads(request.content)
            seen["sha256"] = body["sha256"]
            seen["sha256_amd64"] = body["sha256_amd64"]
            return httpx.Response(200, json={"status": "started"})
        if request.url.path == "/agent-images/build/status":
            return httpx.Response(200, json={
                "state": "success", "returncode": 0, "log_tail": "ok",
            })
        return httpx.Response(404)

    async with _harness(
        fake_redis, manifest=manifest,
        latest={
            "version": "3.2.0",
            "sha256": "wrong-arm",
            "sha256_amd64": "wrong-x64",
        },
        handler=handler,
    ):
        await runner.run_update("omp", session=async_session)

    assert bridge_versions == ["3.1.0"]
    assert seen == {"sha256": "target-arm", "sha256_amd64": "target-x64"}
    assert manifest.data["omp"]["version"] == "3.1.0"


async def test_omp_sha_download_timeout_says_timeout(async_session, fake_redis):
    manifest = FakeManifest({
        "omp": {"version": "3.0.0", "sha256": "old", "sha256_amd64": "old64"},
    })

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/agent-images/omp-sha256":
            raise httpx.ReadTimeout("timed out")
        return httpx.Response(404)

    async with _harness(
        fake_redis, manifest=manifest,
        latest={"version": "3.1.0", "sha256": None, "sha256_amd64": None},
        handler=handler,
    ):
        await runner.run_update("omp", session=async_session)

    prog = await _read_progress(fake_redis)
    assert prog["phase"] == "failed"
    assert "timeout" in prog["error"].lower(), prog["error"]
    assert "not reachable" not in prog["error"]
    assert manifest.data["omp"] == {
        "version": "3.0.0", "sha256": "old", "sha256_amd64": "old64",
    }


async def test_omp_sha_download_allows_two_large_files_and_skips_known(monkeypatch):
    seen: dict = {}

    async def fake_post(path, body, timeout=30.0):
        seen.update(path=path, body=body, timeout=timeout)
        return httpx.Response(
            200, json={"sha256": "known-arm", "sha256_amd64": "bridge-x64"}
        )

    monkeypatch.setattr(runner, "_bridge_post", fake_post)
    result = await runner._fetch_omp_sha256("3.1.0", sha256="known-arm")

    assert seen["timeout"] >= 600
    assert seen["body"]["version"] == "3.1.0"
    assert seen["body"]["sha256"] == "known-arm"
    assert result == {"sha256": "known-arm", "sha256_amd64": "bridge-x64"}


async def test_omp_sha_failure_fails_before_bump(async_session, fake_redis):
    manifest = FakeManifest({"omp": {"version": "3.0.0", "sha256": "old"}})

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/agent-images/omp-sha256":
            return httpx.Response(502, json={"error": "asset not found"})
        return httpx.Response(404)

    async with _harness(
        fake_redis, manifest=manifest,
        latest={"version": "3.1.0", "sha256": None},
        handler=handler,
    ) as mocks:
        await runner.run_update("omp", session=async_session)

    prog = await _read_progress(fake_redis)
    assert prog["phase"] == "failed"
    assert "SHA256" in prog["error"]
    # manifest untouched — the failure happened before the bump
    assert manifest.data["omp"] == {"version": "3.0.0", "sha256": "old"}
    mocks["mark"].assert_not_awaited()


# ── build timeout ─────────────────────────────────────────────────────────

async def test_build_timeout_fails_and_rolls_back(async_session, fake_redis):
    manifest = FakeManifest({"claude": {"version": "2.0.0"}})

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/agent-images/build":
            return httpx.Response(200, json={"status": "started"})
        if request.url.path == "/agent-images/build/status":
            return httpx.Response(200, json={"state": "running", "log_tail": "…"})
        return httpx.Response(404)

    with patch.object(runner, "BUILD_TIMEOUT", 0):
        async with _harness(
            fake_redis, manifest=manifest,
            latest={"version": "2.1.0", "sha256": None},
            handler=handler,
        ):
            await runner.run_update("claude", session=async_session)

    prog = await _read_progress(fake_redis)
    assert prog["phase"] == "failed"
    assert "timed out" in prog["error"]
    assert manifest.data["claude"]["version"] == "2.0.0"


# ── start_update guards ───────────────────────────────────────────────────

async def test_start_update_unknown_tool(async_session, fake_redis):
    with patch.object(runner, "get_redis", _fake_get_redis(fake_redis)):
        with pytest.raises(runner.UnknownTool):
            await runner.start_update("nope")


async def test_start_update_double_start_raises(async_session, fake_redis):
    created: list = []

    def _fake_create_task(coro):
        # don't actually run the background update; just close the coroutine
        coro.close()
        created.append(coro)
        return None

    with patch.object(runner, "get_redis", _fake_get_redis(fake_redis)), \
            patch.object(runner.asyncio, "create_task", _fake_create_task):
        token = await runner.start_update("claude")
        # lock is now held → second start rejected
        with pytest.raises(runner.UpdateAlreadyRunning):
            await runner.start_update("claude")

    assert len(created) == 1
    # lock value is the returned per-run token, not the tool name
    assert await fake_redis.get(RedisKeys.cli_update_lock()) == token


async def test_start_update_spawns_task_and_holds_lock(async_session, fake_redis):
    spawned: list = []

    def _fake_create_task(coro):
        coro.close()
        spawned.append(coro)
        return None

    with patch.object(runner, "get_redis", _fake_get_redis(fake_redis)), \
            patch.object(runner.asyncio, "create_task", _fake_create_task):
        token = await runner.start_update("omp")

    assert len(spawned) == 1
    # lock is held under the returned token with a bounded TTL
    assert await fake_redis.get(RedisKeys.cli_update_lock()) == token
    assert 0 < await fake_redis.ttl(RedisKeys.cli_update_lock()) <= runner._LOCK_TTL


# ── Finding 1: no rollback after a successful build ───────────────────────

async def test_recreate_failure_keeps_manifest_bumped(async_session, fake_redis):
    """Build succeeded → the image is already the new version. A failure in the
    post-build tail (recreate/emit) must leave the manifest bumped, not roll it
    back, and flag the failure as a post-build one."""
    manifest = FakeManifest({"claude": {"version": "2.0.0"}})
    mark = AsyncMock(side_effect=RuntimeError("recreate marking blew up"))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/agent-images/build":
            return httpx.Response(200, json={"status": "started"})
        if request.url.path == "/agent-images/build/status":
            return httpx.Response(200, json={
                "state": "success", "returncode": 0, "log_tail": "done",
            })
        return httpx.Response(404)

    async with _harness(
        fake_redis, manifest=manifest,
        latest={"version": "2.1.0", "sha256": None},
        handler=handler, mark=mark,
    ):
        await runner.run_update("claude", session=async_session)

    prog = await _read_progress(fake_redis)
    assert prog["phase"] == "failed"
    assert "Build ok" in prog["error"]
    # manifest stays at the freshly-built version — NOT rolled back
    assert manifest.data["claude"]["version"] == "2.1.0"

    events = await _events(async_session)
    assert any(e.event_type == "cli.update_failed" for e in events)
    # lock still released
    assert await fake_redis.get(RedisKeys.cli_update_lock()) is None


# ── Finding 2: early failure (read_manifest) still frees the lock ─────────

async def test_read_manifest_failure_releases_lock(async_session, fake_redis):
    manifest = FakeManifest({"claude": {"version": "2.0.0"}})
    await fake_redis.set(RedisKeys.cli_update_lock(), "tok", ex=runner._LOCK_TTL)

    def boom():
        raise RuntimeError("manifest unreadable")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    async with _harness(
        fake_redis, manifest=manifest,
        latest={"version": "2.1.0", "sha256": None},
        handler=handler, read_override=boom,
    ):
        await runner.run_update("claude", token="tok", session=async_session)

    # lock freed despite the failure happening before the phase machine started
    assert await fake_redis.get(RedisKeys.cli_update_lock()) is None
    prog = await _read_progress(fake_redis)
    assert prog["phase"] == "failed"


# ── Finding 3: progress records carry a TTL ───────────────────────────────

async def test_progress_written_with_ttl(async_session, fake_redis):
    manifest = FakeManifest({"claude": {"version": "2.0.0"}})

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/agent-images/build":
            return httpx.Response(200, json={"status": "started"})
        if request.url.path == "/agent-images/build/status":
            return httpx.Response(200, json={
                "state": "success", "returncode": 0, "log_tail": "done",
            })
        return httpx.Response(404)

    async with _harness(
        fake_redis, manifest=manifest,
        latest={"version": "2.1.0", "sha256": None},
        handler=handler,
    ):
        await runner.run_update("claude", session=async_session)

    ttl = await fake_redis.ttl(RedisKeys.cli_update_progress())
    assert 0 < ttl <= runner._PROGRESS_TTL


# ── Finding 4: owner-checked lock release + TTL renewal ────────────────────

async def test_release_lock_respects_owner_token(fake_redis):
    key = RedisKeys.cli_update_lock()

    # foreign token → never deleted
    await fake_redis.set(key, "other")
    await runner._release_lock(fake_redis, "mine")
    assert await fake_redis.get(key) == "other"

    # own token → released
    await runner._release_lock(fake_redis, "other")
    assert await fake_redis.get(key) is None

    # token None (direct test calls) → unconditional delete, no-op when absent
    await fake_redis.set(key, "x")
    await runner._release_lock(fake_redis, None)
    assert await fake_redis.get(key) is None


async def test_poll_renews_lock_ttl(fake_redis):
    """A long build must refresh its own lock TTL so it doesn't expire mid-run."""
    key = RedisKeys.cli_update_lock()
    await fake_redis.set(key, "mine", ex=50)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"state": "success", "log_tail": "ok"})

    with patch.object(runner, "_client", _mock_transport(handler)), \
            patch.object(runner, "_LOCK_RENEW_EVERY", 0), \
            patch.object(runner.asyncio, "sleep", AsyncMock()):
        await runner._poll_build(
            fake_redis, "claude", "2.0.0", "2.1.0", token="mine",
        )

    # TTL bumped from the initial 50s back up toward the full lease
    assert await fake_redis.ttl(key) > 100


async def test_poll_does_not_renew_foreign_lock(fake_redis):
    """If the lock is already held by a different token, don't extend it."""
    key = RedisKeys.cli_update_lock()
    await fake_redis.set(key, "other", ex=50)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"state": "success", "log_tail": "ok"})

    with patch.object(runner, "_client", _mock_transport(handler)), \
            patch.object(runner, "_LOCK_RENEW_EVERY", 0), \
            patch.object(runner.asyncio, "sleep", AsyncMock()):
        await runner._poll_build(
            fake_redis, "claude", "2.0.0", "2.1.0", token="mine",
        )

    # foreign lease untouched (still counting down from ~50s)
    assert 0 < await fake_redis.ttl(key) <= 50
