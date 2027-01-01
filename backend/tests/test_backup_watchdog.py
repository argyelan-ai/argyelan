"""Watchdog notices for a failed backup, once per failed attempt."""
from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.watchdog import health_checks


class FakeRedis:
    def __init__(self):
        self.data: dict[str, object] = {}

    async def get(self, key):
        value = self.data.get(key)
        return value if isinstance(value, str) else None

    async def set(self, key, value, ex=None, nx=False):
        self.data[key] = str(value)
        return True

    async def delete(self, key):
        self.data.pop(key, None)
        return 1

    async def lpush(self, key, value):
        bucket = self.data.setdefault(key, [])
        assert isinstance(bucket, list)
        bucket.insert(0, value)
        return len(bucket)

    async def ltrim(self, key, start, end):
        bucket = self.data.get(key)
        if isinstance(bucket, list):
            self.data[key] = bucket[start:end + 1]
        return True


class FakeSession:
    def __init__(self):
        self.events: list[SimpleNamespace] = []

    async def exec(self, _statement):
        return SimpleNamespace(all=lambda: list(self.events))


class RedisSetFail(FakeRedis):
    async def set(self, key, value, ex=None, nx=False):
        if key == "mc:watchdog:backup_notified":
            raise RuntimeError("redis write failed")
        return await super().set(key, value, ex=ex, nx=nx)


def write_status(mc: Path, **over) -> Path:
    values = {
        "db_kb": "10",
        "data_kb": "20",
        "last_success": "2026-12-29T03:00:00Z",
        "last_attempt": "2026-12-30T03:00:00Z",
        "outcome": "failed",
        "reason": "no_space",
    }
    values.update(over)
    path = mc / "backup-status"
    path.write_text("".join(f"{k}={v}\n" for k, v in values.items()))
    return path


async def _check(monkeypatch, mc: Path, redis: FakeRedis):
    emit = AsyncMock()
    monkeypatch.setattr(health_checks, "mc_home", lambda: mc)
    monkeypatch.setattr(health_checks, "get_redis", AsyncMock(return_value=redis))
    monkeypatch.setattr(health_checks, "emit_event", emit)
    mixin = health_checks.HealthChecksMixin()
    await mixin._check_backup_watchdog(object())
    return emit


@pytest.mark.asyncio
async def test_one_notice_per_failed_attempt_over_rounds_and_restart(tmp_path, monkeypatch):
    mc = tmp_path / ".mc"
    mc.mkdir()
    write_status(mc)
    redis = FakeRedis()
    emit = AsyncMock()
    monkeypatch.setattr(health_checks, "mc_home", lambda: mc)
    monkeypatch.setattr(health_checks, "get_redis", AsyncMock(return_value=redis))
    monkeypatch.setattr(health_checks, "emit_event", emit)

    first_worker = health_checks.HealthChecksMixin()
    for _ in range(3):
        await first_worker._check_backup_watchdog(object())
    assert emit.await_count == 1

    # A restarted worker with the same Redis must not report the same attempt again.
    restarted = health_checks.HealthChecksMixin()
    await restarted._check_backup_watchdog(object())
    assert emit.await_count == 1

    args, kwargs = emit.call_args
    assert args[1] == "system.backup_failed"
    assert kwargs["severity"] == "critical"
    assert args[2] == (
        "The last backup failed: not enough free disk space. "
        "Last complete backup: 29 Dec 2026, 03:00 UTC. "
        "Make room on the disk, then run it again."
    )
    assert kwargs["detail"]["reason"] == "no_space"
    assert kwargs["detail"]["last_success"] == "2026-12-29T03:00:00Z"
    assert kwargs["i18n"][0] == "backup_failed_no_space"
    assert kwargs["i18n"][1]["last_success"] == "2026-12-29T03:00:00Z"


@pytest.mark.asyncio
async def test_success_ends_it_and_a_new_failure_is_reported(tmp_path, monkeypatch):
    mc = tmp_path / ".mc"
    mc.mkdir()
    write_status(mc)
    redis = FakeRedis()
    emit = AsyncMock()
    monkeypatch.setattr(health_checks, "mc_home", lambda: mc)
    monkeypatch.setattr(health_checks, "get_redis", AsyncMock(return_value=redis))
    monkeypatch.setattr(health_checks, "emit_event", emit)
    mixin = health_checks.HealthChecksMixin()

    await mixin._check_backup_watchdog(object())
    assert emit.await_count == 1

    write_status(mc, outcome="ok", reason="", last_attempt="2026-12-31T03:00:00Z")
    await mixin._check_backup_watchdog(object())
    assert emit.await_count == 1

    write_status(mc, outcome="failed", reason="db_dump",
                 last_attempt="2027-01-01T03:00:00Z")
    await mixin._check_backup_watchdog(object())
    assert emit.await_count == 2
    assert emit.call_args.args[1] == "system.backup_failed"
    assert emit.call_args.kwargs["i18n"][0] == "backup_failed_db_dump"


@pytest.mark.asyncio
async def test_redis_failure_after_notice_still_reports_once(tmp_path, monkeypatch):
    mc = tmp_path / ".mc"
    mc.mkdir()
    write_status(mc)
    redis = RedisSetFail()
    session = FakeSession()
    emitted = []

    async def fake_emit(sess, event_type, title, severity="info", **kwargs):
        emitted.append((event_type, title, kwargs))
        sess.events.append(SimpleNamespace(detail=kwargs.get("detail")))

    monkeypatch.setattr(health_checks, "mc_home", lambda: mc)
    monkeypatch.setattr(health_checks, "get_redis", AsyncMock(return_value=redis))
    monkeypatch.setattr(health_checks, "emit_event", fake_emit)
    for _ in range(3):
        await health_checks.HealthChecksMixin()._check_backup_watchdog(session)
    assert len(emitted) == 1, emitted
    # A restarted worker with Redis still not storing the mark must not repeat either.
    await health_checks.HealthChecksMixin()._check_backup_watchdog(session)
    assert len(emitted) == 1, emitted


class BrokenReadSession:
    """Like Postgres: after a failed statement nothing works until a rollback."""

    def __init__(self):
        self.broken = False

    async def exec(self, _statement):
        self.broken = True
        raise RuntimeError("database error")

    async def rollback(self):
        self.broken = False


@pytest.mark.asyncio
async def test_failed_read_of_stored_notices_does_not_lose_the_notice(tmp_path, monkeypatch):
    mc = tmp_path / ".mc"
    mc.mkdir()
    write_status(mc)
    emitted = []

    async def fake_emit(sess, event_type, title, severity="info", **kwargs):
        if sess.broken:
            raise RuntimeError("current transaction is aborted")
        emitted.append(event_type)

    monkeypatch.setattr(health_checks, "mc_home", lambda: mc)
    monkeypatch.setattr(health_checks, "get_redis", AsyncMock(return_value=FakeRedis()))
    monkeypatch.setattr(health_checks, "emit_event", fake_emit)
    await health_checks.HealthChecksMixin()._check_backup_watchdog(BrokenReadSession())
    assert emitted == ["system.backup_failed"]


@pytest.mark.asyncio
async def test_system_check_call_path_reports_backup(tmp_path, monkeypatch):
    mc = tmp_path / ".mc"
    mc.mkdir()
    write_status(mc)
    redis = FakeRedis()
    emit = AsyncMock()
    monkeypatch.setattr(health_checks, "mc_home", lambda: mc)
    monkeypatch.setattr(health_checks, "get_redis", AsyncMock(return_value=redis))
    monkeypatch.setattr(health_checks, "emit_event", emit)
    monkeypatch.setattr(health_checks.psutil, "cpu_percent", lambda interval=None: 5.0)
    monkeypatch.setattr(
        health_checks.psutil, "virtual_memory",
        lambda: SimpleNamespace(percent=40.0, used=1, total=2),
    )
    monkeypatch.setattr(
        health_checks.psutil, "disk_usage",
        lambda _path: SimpleNamespace(percent=40.0, free=10 * 1024 ** 3, used=1, total=2),
    )
    await health_checks.HealthChecksMixin()._collect_system_metrics(1.0, 1.0, object())
    assert emit.await_count == 1
    assert emit.call_args.args[1] == "system.backup_failed"


@pytest.mark.parametrize("reason,first,third", [
    ("no_space", "The last backup failed: not enough free disk space.",
     "Make room on the disk, then run it again."),
    ("db_dump", "The last backup failed: the database could not be saved.",
     "The reason is in the backup log."),
    ("data_archive", "The last backup failed: the files could not be saved.",
     "The reason is in the backup log."),
    ("env", "The last backup failed: the keys could not be encrypted.",
     "The reason is in the backup log."),
    ("unknown", "The last backup failed: it stopped before the end.",
     "The reason is in the backup log."),
])
def test_backend_notice_exact_words_and_utc_time(reason, first, third):
    code, title = health_checks._backup_notice(reason, "2026-12-29T02:13:00Z")
    assert code == f"backup_failed_{reason}"
    assert title == f"{first} Last complete backup: 29 Dec 2026, 02:13 UTC. {third}"


@pytest.mark.parametrize("reason", ["no_space", "db_dump", "data_archive", "env", "unknown"])
def test_backend_notice_without_previous_success_uses_first_code(reason):
    code, title = health_checks._backup_notice(reason, "")
    assert code == f"backup_failed_{reason}_first"
    assert "There is no complete backup yet." in title
    assert "Last complete backup:" not in title


@pytest.mark.asyncio
async def test_leading_zero_status_is_damaged_and_silent(tmp_path, monkeypatch, caplog):
    mc = tmp_path / ".mc"
    mc.mkdir()
    write_status(mc, db_kb="08", data_kb="0012")
    redis = FakeRedis()
    emit = AsyncMock()
    monkeypatch.setattr(health_checks, "mc_home", lambda: mc)
    monkeypatch.setattr(health_checks, "get_redis", AsyncMock(return_value=redis))
    monkeypatch.setattr(health_checks, "emit_event", emit)
    with caplog.at_level(logging.DEBUG, logger="mc.watchdog"):
        await health_checks.HealthChecksMixin()._check_backup_watchdog(object())
    assert emit.await_count == 0
    assert len([r for r in caplog.records if r.levelno == logging.DEBUG]) == 1


@pytest.mark.asyncio
async def test_missing_or_damaged_file_is_silent_one_debug_line(tmp_path, monkeypatch, caplog):
    mc = tmp_path / ".mc"
    mc.mkdir()
    redis = FakeRedis()
    emit = AsyncMock()
    monkeypatch.setattr(health_checks, "mc_home", lambda: mc)
    monkeypatch.setattr(health_checks, "get_redis", AsyncMock(return_value=redis))
    monkeypatch.setattr(health_checks, "emit_event", emit)
    mixin = health_checks.HealthChecksMixin()

    with caplog.at_level(logging.DEBUG, logger="mc.watchdog"):
        await mixin._check_backup_watchdog(object())
    assert emit.await_count == 0
    assert len([r for r in caplog.records if r.levelno == logging.DEBUG]) == 1
    caplog.clear()

    (mc / "backup-status").write_text("not a status file\n")
    with caplog.at_level(logging.DEBUG, logger="mc.watchdog"):
        await mixin._check_backup_watchdog(object())
    assert emit.await_count == 0
    assert len([r for r in caplog.records if r.levelno == logging.DEBUG]) == 1
