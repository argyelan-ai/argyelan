import json
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, StrictBool
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlalchemy import text

from app.auth import Role, require_role, require_user
from app.config import settings
from app.database import get_session
from app.redis_client import RedisKeys, get_redis
from app.services.service_heartbeat import service_status
from app.services.task_runner import task_runner
from app.services.watchdog import watchdog
from app.utils import ensure_aware, utcnow

router = APIRouter()

# "online" in the product sense = the agent is alive (heartbeating). idle/busy/working
# are all signs of life — counting only the literal "online" made the UI
# show "0/N online" while the whole fleet was running (2nd instance of
# the A2 bug from 2026-07-02; fixed at the source instead of per frontend component).
ALIVE_AGENT_STATUSES = ("online", "busy", "idle", "working")
_start_time = utcnow()


def _stale_after(interval: int) -> int:
    """A loop beats once per tick (check duration + interval sleep). Four
    missed intervals, at least two minutes, before we call it stale."""
    return max(4 * interval, 120)


@router.get("/health")
async def health(request: Request, session: AsyncSession = Depends(get_session)):
    """Returns the health status with general status, app version, and review monitoring data.

    The response contains `status`, `version`, and `review_monitoring` with the count of
    review tasks and the age of the oldest review task in minutes.

    When the MC home tree (`~/.mc`) is not writable for the backend, `status` is
    `degraded` and `mc_home` says which directory, which uid owns it, which uid the
    backend runs as and what to do (`hint`). The answer stays HTTP 200 so the rest
    of the stack still starts and the operator can read the reason.

    When `SECRETS_ENCRYPTION_KEY` no longer matches the key this database's
    secrets were encrypted with (e.g. the DB moved to a new host without its
    matching `.env`), `status` is `degraded` and `message` explains it — never
    the key or any decrypted value.
    """
    from app.services.mc_home_preflight import health_detail
    from app.services.secrets_probe import secrets_decryptable
    from app.models.task import Task
    from sqlmodel import func, select

    review_tasks_count = (
        await session.exec(select(func.count(Task.id)).where(Task.status == "review"))
    ).one()
    oldest_review_updated_at = (
        await session.exec(select(func.min(Task.updated_at)).where(Task.status == "review"))
    ).one()

    oldest_review_task_age_minutes = None
    if oldest_review_updated_at:
        oldest_review_task_age_minutes = int(
            (utcnow() - ensure_aware(oldest_review_updated_at)).total_seconds() / 60
        )

    body = {
        "status": "ok",
        "version": request.app.version,
        "review_monitoring": {
            "review_tasks_count": review_tasks_count,
            "oldest_review_task_age_minutes": oldest_review_task_age_minutes,
        },
    }
    mc_home = health_detail()
    if mc_home is not None:
        body["status"] = "degraded"
        body["mc_home"] = mc_home
    if not secrets_decryptable():
        body["status"] = "degraded"
        body["message"] = (
            "secrets cannot be decrypted — restore the .env that belongs to "
            "this database (see backup docs)"
        )
    return body


@router.get("/api/v1/system/version")
async def system_version(current_user = Depends(require_user)):
    """Current version + update hint (GitHub releases, 24h cache)."""
    from app.services.update_check import get_latest_release, is_newer

    latest = await get_latest_release()
    return {
        "current": settings.app_version,
        "latest": latest.get("tag"),
        "release_url": latest.get("url"),
        "update_available": is_newer(latest.get("tag"), settings.app_version),
    }


@router.get("/api/v1/system/alerts")
async def system_alerts(
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_user),
):
    """Alerts contributed by verticals for the Home page (hooks.home_alert_providers).

    Computed live on every call — an alert vanishes as soon as its cause is
    fixed. Empty list in a stripped installation (no providers registered).
    """
    from app.verticals.hooks import collect_home_alerts

    return {"alerts": await collect_home_alerts(session)}


@router.get("/api/v1/system/daily-metrics")
async def system_daily_metrics(
    tz: str | None = None,
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_user),
):
    """The daily metrics digest (M1–M6) for the Home page — MC first, the
    Slack/Telegram copy stays optional. Computed live on every call with the
    same code as the digest (app/services/daily_metrics_digest.py). The usage
    of the week is the Insights answer's, in the scope this account may see;
    ``tz`` as there."""
    from app.auth import has_role
    from app.services.daily_metrics_digest import compute_daily_metrics

    now = utcnow()
    metrics = await compute_daily_metrics(
        session, now=now, admin=has_role(current_user, Role.ADMIN), tz=_usage_zone(tz))
    return {**metrics, "computed_at": now.isoformat()}


@router.get("/api/v1/system/operator-minutes")
async def system_operator_minutes(
    weeks: int = 6,
    tz: str | None = None,
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_user),
):
    """Operator minutes per finished job per ISO week — an estimate, split
    head vs. fleet (ROADMAP E1 comparison). Read-only; rules and constants:
    app/services/operator_minutes.py. weeks is clamped to 1..26."""
    from app.services.operator_minutes import operator_minutes_by_week
    from app.services.usage_baseline import zone

    try:
        zone(tz)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return await operator_minutes_by_week(session, weeks=weeks, tz=tz)


@router.get("/api/v1/system/journeys")
async def system_journeys(current_user=Depends(require_user)):
    """Last night's journey-test result for the Home line (docs/journeys.md).

    Read from the runner's ``~/.mc/journeys/last.json``; ``result`` is None
    until a run has written one (Home then shows nothing)."""
    from app.services import journeys_result

    return {"result": journeys_result.load()}


@router.get("/api/v1/system/status")
async def system_status(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_user),
):
    components: dict = {}

    # Database check
    try:
        t0 = utcnow()
        await session.execute(text("SELECT 1"))
        latency = (utcnow() - t0).total_seconds() * 1000
        components["database"] = {"status": "ok", "latency_ms": round(latency, 1)}
    except Exception as e:
        components["database"] = {"status": "error", "error": str(e)}

    # Redis check
    try:
        redis = await get_redis()
        t0 = utcnow()
        await redis.ping()
        latency = (utcnow() - t0).total_seconds() * 1000
        components["redis"] = {"status": "ok", "latency_ms": round(latency, 1)}
    except Exception as e:
        components["redis"] = {"status": "error", "error": str(e)}

    # Phase 29: Gateway component removed. The openclaw gateway runtime is
    # sunset; the /api/v1/system/status response no longer includes
    # `components["gateway"]`. Frontend (Phase 31) will adapt.

    # Background loops. Since the worker container split they run in the
    # worker process, not here — asking only this process's singletons said
    # "stopped" while the watchdog was running. Each loop writes a Redis
    # heartbeat per tick; a loop running in this process still counts.
    wd_status, wd_beat = await service_status(
        "watchdog",
        local_running=watchdog.running,
        stale_after_seconds=_stale_after(watchdog.interval),
    )
    if wd_status["source"] == "local":
        last_check = watchdog.last_check_at.isoformat() if watchdog.last_check_at else None
        checks_total = watchdog.checks_total
    else:
        last_check = (wd_beat or {}).get("last_check_at")
        checks_total = (wd_beat or {}).get("checks_total", 0)
    components["watchdog"] = {
        **wd_status,
        "last_check": last_check,
        "checks_total": checks_total,
    }

    tr_status, _ = await service_status(
        "task_runner",
        local_running=task_runner.running,
        stale_after_seconds=_stale_after(task_runner.interval),
    )
    components["task_runner"] = tr_status

    overall = "healthy" if all(
        c.get("status") in ("ok", "running") for c in components.values()
    ) else "degraded"

    # Agent health summary
    from app.models.agent import Agent
    from sqlmodel import func, select

    agents_total = (await session.exec(select(func.count(Agent.id)))).one()
    agents_online = (
        await session.exec(select(func.count(Agent.id)).where(Agent.status.in_(ALIVE_AGENT_STATUSES)))
    ).one()
    agents_offline = (
        await session.exec(select(func.count(Agent.id)).where(Agent.status == "offline"))
    ).one()

    # Current system resources from Redis
    resources = None
    try:
        redis = await get_redis()
        raw = await redis.get(RedisKeys.system_metrics_current())
        if raw:
            resources = json.loads(raw)
    except Exception:
        pass

    return {
        "status": overall,
        "components": components,
        "resources": resources,
        "agents": {
            "total": agents_total,
            "online": agents_online,
            "offline": agents_offline,
        },
        "uptime_seconds": int((utcnow() - _start_time).total_seconds()),
        "version": request.app.version,
    }


@router.get("/api/v1/system/metrics/history")
async def system_metrics_history(
    current_user=Depends(require_user),
):
    """Last 60 system metrics snapshots (oldest first) for sparklines."""
    try:
        redis = await get_redis()
        raw_list = await redis.lrange(RedisKeys.system_metrics_history(), 0, 59)
        # Redis list is LIFO (newest first), reversed for chronological order
        snapshots = [json.loads(item) for item in reversed(raw_list)]
    except Exception:
        snapshots = []

    return {"snapshots": snapshots, "count": len(snapshots)}


@router.get("/api/v1/system/metrics")
async def system_metrics(
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_user),
):
    from app.models.agent import Agent
    from app.models.approval import Approval
    from app.models.task import Task
    from sqlmodel import func, select

    tasks_total = (await session.exec(select(func.count(Task.id)))).one()
    tasks_active = (
        await session.exec(select(func.count(Task.id)).where(Task.status == "in_progress"))
    ).one()
    # Same roster and split as /agents: archived agents are hidden there, and a
    # paused agent still heartbeats ("idle") — so "online" alone read 14/14
    # with 12 agents paused. `online` stays for API compatibility, counted over
    # the same roster so it never exceeds `total`.
    roster = select(func.count(Agent.id)).where(Agent.archived_at.is_(None))
    agents_total = (await session.exec(roster)).one()
    agents_paused = (
        await session.exec(roster.where(Agent.operational_mode == "paused"))
    ).one()
    agents_online = (
        await session.exec(roster.where(Agent.status.in_(ALIVE_AGENT_STATUSES)))
    ).one()
    approvals_pending = (
        await session.exec(
            select(func.count(Approval.id)).where(Approval.status == "pending")
        )
    ).one()

    return {
        "tasks": {"total": tasks_total, "active": tasks_active},
        "agents": {
            "total": agents_total,
            "active": agents_total - agents_paused,
            "paused": agents_paused,
            "online": agents_online,
        },
        "approvals": {"pending": approvals_pending},
    }


class IntelligenceConfig(BaseModel):
    enabled: bool = True
    interval_seconds: int = Field(default=600, ge=60)  # MEM-05: raise default to 10 min
    analysis_window_days: int = Field(default=7, ge=1)
    ollama_model: str = "qwen2.5-coder:14b"
    temperature: float = Field(default=0.3, ge=0.0, le=1.0)
    max_tokens: int = Field(default=1024, ge=100, le=8192)
    system_prompt: str = ""
    outlier_multiplier: float = Field(default=2.0, gt=1.0)
    success_rate_threshold: float = Field(default=50.0, ge=0.0, le=100.0)
    failure_count_threshold: int = Field(default=5, ge=1)
    # Cooldown between repeated Discord pushes for the *same* persistent
    # anomaly. Without it a 7-day condition re-alerts every analysis cycle.
    anomaly_alert_cooldown_seconds: int = Field(default=21600, ge=60)  # 6h


@router.get("/api/v1/intelligence/config")
async def get_intelligence_config(
    current_user=Depends(require_role(Role.ADMIN)),
):
    """Read intelligence config from Redis (defaults if not present)."""
    try:
        redis = await get_redis()
        raw = await redis.get(RedisKeys.intelligence_config())
        if raw:
            return IntelligenceConfig(**json.loads(raw)).model_dump()
    except Exception:
        pass
    return IntelligenceConfig().model_dump()


@router.put("/api/v1/intelligence/config")
async def update_intelligence_config(
    config: IntelligenceConfig,
    current_user=Depends(require_role(Role.ADMIN)),
):
    """Save intelligence config to Redis (no TTL)."""
    redis = await get_redis()
    await redis.set(
        RedisKeys.intelligence_config(),
        json.dumps(config.model_dump()),
    )
    return config.model_dump()


class UsageScopeUpdate(BaseModel):
    model_config = {"extra": "forbid"}

    machine: StrictBool


async def _usage_scope_view(session: AsyncSession) -> dict:
    from app.services import usage_scope

    return {
        "machine": await usage_scope.machine_enabled(session),
        "readers": await usage_scope.readers(session),
    }


@router.get("/api/v1/intelligence/usage-scope")
async def get_usage_scope(
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_role(Role.ADMIN)),
):
    """What the usage count reads: only Argyelan's own traffic
    (``machine=false``, the default) or everything on this machine. ``readers``
    says which outside sources this install can read at all."""
    return await _usage_scope_view(session)


@router.put("/api/v1/intelligence/usage-scope")
async def put_usage_scope(
    payload: UsageScopeUpdate,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_role(Role.ADMIN)),
):
    """Switch "count everything on this machine" on or off. On also reads
    what is already on disk and was not read before, including what was
    written while it was off. Off stops reading; what was counted stays
    stored."""
    from app.services import usage_scope

    await usage_scope.set_machine(session, payload.machine)
    return await _usage_scope_view(session)


class SourceEndUpdate(BaseModel):
    model_config = {"extra": "forbid"}

    ended: StrictBool


@router.put("/api/v1/intelligence/usage-sources/{source}/ended")
async def put_source_ended(
    source: str,
    payload: SourceEndUpdate,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_role(Role.ADMIN)),
):
    """End an optional source on its warning, or clear that end."""
    from app.services import usage_scope

    try:
        at = await usage_scope.set_source_ended(session, source, payload.ended)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"source": source, "ended": payload.ended, "ended_at": at.isoformat() if at else None}


@router.post("/api/v1/intelligence/trigger")
async def trigger_intelligence(
    current_user=Depends(require_role(Role.ADMIN)),
):
    """Trigger intelligence analysis immediately."""
    from app.services.intelligence import intelligence

    analyzed_at = await intelligence.trigger_analysis()
    return {"analyzed_at": analyzed_at}


# ── Usage overview (Insights) ───────────────────────────────────────


def _usage_zone(tz: str | None) -> str:
    """The zone usage days are counted in: the caller's, else the server's.
    A browser can name one nobody knows ("Etc/Unknown"); that is no reason to
    answer nothing, the answer names the zone it counted in."""
    from app.config import settings
    from app.services.usage_baseline import zone

    try:
        zone(tz)
    except ValueError:
        tz = None
    return tz or settings.usage_timezone


@router.get("/api/v1/intelligence/overview")
async def usage_overview(
    days: int = 371,
    weeks: int = 12,
    tz: str | None = None,
    date_from: date | None = Query(default=None, alias="from"),
    date_to: date | None = Query(default=None, alias="to"),
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """The Insights page in one answer: written tokens and list price per day,
    per week, per source, per model; the services and the money they billed.
    Rules: app/services/usage_overview.py.

    ``from`` and ``to`` (calendar days in ``tz``, both included, both or
    neither, inside the days window and not after today) make ``sources``,
    ``models``, ``services`` and ``paid_week_usd`` speak of those days;
    otherwise they speak of the running week. ``period`` names them, or null.

    Scope ``machine`` (the operator's terminal sessions and the boxes too)
    only for an admin while the usage-scope switch is on; everyone else gets
    ``argyelan``. Paid money and the services set up (voice, dictation,
    Ollama Cloud) only for an admin. days is clamped to 1..371, weeks to 1..26; tz (IANA)
    defaults to settings.usage_timezone. Never a title, folder, session id or
    source file.
    """
    from app.auth import has_role
    from app.services import usage_scope
    from app.services.usage_overview import PeriodError, compute_overview

    admin = has_role(current_user, Role.ADMIN)
    try:
        return await compute_overview(
            session, scope=await usage_scope.scope_for(session, admin=admin),
            days=days, weeks=weeks, tz=_usage_zone(tz),
            date_from=date_from, date_to=date_to, admin=admin)
    except PeriodError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/api/v1/admin/usage/backfill-attribution")
async def backfill_usage_attribution(
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_role(Role.ADMIN)),
):
    """Triggers a task_id backfill for existing model_usage_events.

    The Token Harvester (services/token_harvester.py) only reads each JSONL
    transcript from its stored offset onward — already-harvested lines never
    come back into view, so events that predate a task's workspace_path
    being set (or predate the harvester's task-attribution feature) never
    get re-attributed on their own.

    This endpoint resets ModelUsageHarvestState for every known file
    (processed_lines=0, mtime=0.0), forcing the next regular harvest cycle
    (watchdog, every ~5 cycles / ~2.5min) to re-scan every still-present
    JSONL from the start. Re-scanned lines whose message_uuid is already in
    the DB are never re-inserted (dedup) — but if their event still has
    task_id IS NULL, the harvester's backfill pass UPDATEs it once the
    dispatch marker or the current task_workspace_map resolves a match.
    Events that already have a task are moved only when the transcript's
    dispatch marker names a different, existing task (re-attribution pass;
    the cwd match never moves a tasked row). Events whose source JSONL has
    since been deleted are not reachable and stay as they are — never guessed.

    Runs asynchronously: this endpoint only flips the offset state, the
    actual attribution happens on the harvester's own schedule.

    Sources outside Argyelan (host Claude Code, Grok, Hermes — keyed
    ``terminal:…`` or still by their old plain path) are NOT reset: read from
    the start with "count everything on this machine" on, they would book
    the past, including lines that were never counted before. That is the
    guarded re-read's job (backup, dry run, table per week), not this
    button's. ``skipped_outside_count`` says how many were left alone.
    """
    from sqlmodel import select

    from app.models.model_usage import ModelUsageHarvestState
    from app.services.token_harvester import is_outside_state_key, outside_source_paths

    paths = outside_source_paths()
    result = await session.exec(select(ModelUsageHarvestState))
    states = list(result.all())
    reset = [st for st in states if not is_outside_state_key(st.file_path, paths)]
    for state in reset:
        state.processed_lines = 0
        state.mtime = 0.0
        session.add(state)
    await session.commit()

    return {
        "reset_file_count": len(reset),
        "skipped_outside_count": len(states) - len(reset),
        "note": (
            "Backfill runs asynchronously on the next Token Harvester cycle "
            "(watchdog, ~2.5min interval) — task_id is only updated for "
            "events whose JSONL file still exists on disk."
        ),
    }


# ── System Mode (Operational Controls) ─────────────────────────────

class SystemModeUpdate(BaseModel):
    mode: str = Field(..., pattern="^(active|draining|halted)$")
    reason: str = ""


@router.get("/api/v1/system/mode")
async def get_system_mode_endpoint(
    current_user=Depends(require_user),
):
    """Read the current system mode and metadata."""
    from app.services.operations import get_system_mode_meta
    return await get_system_mode_meta()


@router.put("/api/v1/system/mode")
async def set_system_mode_endpoint(
    payload: SystemModeUpdate,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_role(Role.ADMIN)),
):
    """Change system mode (admin only)."""
    from app.services.operations import set_system_mode
    from app.services.activity import emit_event

    meta = await set_system_mode(payload.mode, str(current_user.id), payload.reason)

    await emit_event(
        session, "system.mode_changed",
        f"System Mode: {meta['previous_mode']} → {payload.mode}",
        detail=meta,
    )

    return meta


# ── Autonomy Settings (Theme 3: Wave 2) ──────────────────────────


@router.get("/api/v1/settings/autonomy")
async def get_autonomy_settings(
    current_user=Depends(require_user),
):
    """Autonomy levels for all action types."""
    from app.services.autonomy import get_autonomy_config, AUTONOMY_DEFAULTS
    config = await get_autonomy_config()
    return {"levels": config, "defaults": AUTONOMY_DEFAULTS}


class AutonomyUpdate(BaseModel):
    levels: dict[str, str]  # action_type -> "L1"|"L2"|"L3"


@router.patch("/api/v1/settings/autonomy")
async def update_autonomy_settings(
    payload: AutonomyUpdate,
    current_user=Depends(require_role(Role.ADMIN)),
):
    """Adjust autonomy levels (admin only)."""
    from app.services.autonomy import set_autonomy_config
    config = await set_autonomy_config(payload.levels)
    return {"levels": config}


# ── Usage / Model Tracking V1 (Theme 4: Wave 2) ──────────────────
#
# Honest V1: shows only what's actually measurable.
# - Which agent uses which model (from the agent.model DB field)
# - Context snapshot per agent (point-in-time value, not a cumulative counter)
# - Tasks completed per agent (from agent.total_tasks_completed)
# - Heartbeat model_id shows the active model (Redis snapshot, not a counter)
#
# What is NOT measured (V2):
# - Token in/out per request (needs gateway integration)
# - Cost (needs token measurement)
# - Time-window-based aggregation (needs periodic snapshots)


@router.get("/api/v1/analytics/usage")
async def get_usage_analytics(
    agent_id: str | None = None,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Agent & Model Usage — honest snapshot.

    Shows: which agent uses which model, context state, tasks completed.
    Does NOT show: token consumption, cost (not measurable without gateway integration).
    """
    import uuid as _uuid
    from app.models.agent import Agent
    from sqlmodel import select

    query = select(Agent).where(Agent.status != "archived")
    if agent_id:
        query = query.where(Agent.id == _uuid.UUID(agent_id))

    result = await session.exec(query)
    agents = result.all()

    # Redis: current model from the last heartbeat
    redis = await get_redis()
    agents_data = []
    model_summary: dict[str, int] = {}  # model_id -> agent_count

    for agent in agents:
        # Heartbeat model_id from Redis (snapshot, not a counter)
        heartbeat_model = None
        try:
            raw = await redis.get(f"mc:agent:{agent.id}:heartbeat_model")
            if raw:
                heartbeat_model = raw.decode() if isinstance(raw, bytes) else raw
        except Exception:
            pass

        active_model = heartbeat_model or agent.model
        if active_model:
            model_summary[active_model] = model_summary.get(active_model, 0) + 1

        agents_data.append({
            "agent_id": str(agent.id),
            "name": agent.name,
            "emoji": agent.emoji,
            "model": active_model,
            "status": agent.status,
            "run_state": agent.run_state,
            "context_tokens": agent.context_tokens,
            "context_max": agent.context_max,
            "context_pct": (round(agent.context_tokens / agent.context_max * 100) if (agent.context_max > 0 and agent.context_tokens is not None) else None),
            "tasks_completed": agent.total_tasks_completed,
            "total_compactions": agent.total_compactions,
            "last_seen_at": agent.last_seen_at.isoformat() if agent.last_seen_at else None,
        })

    return {
        "agents": agents_data,
        "models": model_summary,
        "total_agents": len(agents_data),
        "total_tasks_completed": sum(a["tasks_completed"] for a in agents_data),
    }
