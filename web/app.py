"""
Helix Web Admin UI
FastAPI backend on port 18791. WebSocket hub for real-time chat.
JWT auth. REST endpoints for sessions, memory, config, logs, crons.
"""

import asyncio
import collections
import json
import logging
import re
import time
import zoneinfo
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import hmac
import jwt
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException, Depends, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel, Field

from core.config import get_config, save_config
from core.skill_manager import create_skill, list_skills, read_skill, write_skill
from security.secrets import get_secret, set_secret
from security.input_validator import sanitize_for_context
from channels.slash_commands import handle_slash
from main import VERSION

logger = logging.getLogger("helix.web")

app = FastAPI(title="Helix Admin", version=VERSION)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:18791", "http://127.0.0.1:18791"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

_bearer = HTTPBearer(auto_error=False)

# Global references set by main.py
_session_manager = None
_agent_loop = None
_scheduler = None
_queue_manager = None
_job_store = None
_job_service = None

# ─── Login brute-force protection ─────────────────────────────────────────────
# Maps client IP -> deque of failed-attempt timestamps.
_LOGIN_FAILURES: dict[str, collections.deque] = collections.defaultdict(
    lambda: collections.deque()
)
_LOGIN_MAX_FAILURES = 5          # attempts
_LOGIN_WINDOW_SECONDS = 60       # rolling window
_LOGIN_LOCKOUT_SECONDS = 300     # 5-minute lockout after max failures
# Maps client IP -> time.time() until which logins are refused.
_LOGIN_LOCKED_UNTIL: dict[str, float] = {}

def _check_login_rate(ip: str) -> bool:
    """Return True if the IP is allowed to attempt login, False if locked out."""
    now = time.time()
    locked_until = _LOGIN_LOCKED_UNTIL.get(ip)
    if locked_until is not None:
        if now < locked_until:
            return False
        # Lockout expired: start over with a clean slate
        del _LOGIN_LOCKED_UNTIL[ip]
        _LOGIN_FAILURES[ip].clear()
    return True

def _record_login_failure(ip: str) -> None:
    """Record a failed attempt; max failures within the window locks the IP out."""
    now = time.time()
    dq = _LOGIN_FAILURES[ip]
    # Purge entries outside the window
    while dq and now - dq[0] > _LOGIN_WINDOW_SECONDS:
        dq.popleft()
    dq.append(now)
    if len(dq) >= _LOGIN_MAX_FAILURES:
        _LOGIN_LOCKED_UNTIL[ip] = now + _LOGIN_LOCKOUT_SECONDS
        dq.clear()

# ─── WebSocket per-connection rate limiting ────────────────────────────────────
_WS_RATE_PER_MINUTE = 30        # max messages per rolling minute per connection
_WS_RATE_PER_HOUR   = 200       # max messages per rolling hour per connection

class _WSRateLimiter:
    """Sliding-window rate limiter for a single WebSocket connection."""
    def __init__(self):
        self._minute: collections.deque = collections.deque()
        self._hour:   collections.deque = collections.deque()

    def check(self) -> Optional[str]:
        now = time.time()
        while self._minute and now - self._minute[0] > 60:
            self._minute.popleft()
        while self._hour and now - self._hour[0] > 3600:
            self._hour.popleft()
        if len(self._minute) >= _WS_RATE_PER_MINUTE:
            return f"Rate limited: {_WS_RATE_PER_MINUTE} messages/minute exceeded"
        if len(self._hour) >= _WS_RATE_PER_HOUR:
            return f"Rate limited: {_WS_RATE_PER_HOUR} messages/hour exceeded"
        self._minute.append(now)
        self._hour.append(now)
        return None

# ─── Model ID allowlist pattern ───────────────────────────────────────────────
_MODEL_ID_RE = re.compile(r'^[a-zA-Z0-9._:-]{1,100}$')


def init_web(session_manager, agent_loop, scheduler=None, queue_manager=None):
    global _session_manager, _agent_loop, _scheduler, _queue_manager
    _session_manager = session_manager
    _agent_loop = agent_loop
    _scheduler = scheduler
    _queue_manager = queue_manager


def init_jobs_web(store, service):
    global _job_store, _job_service
    _job_store, _job_service = store, service


def _jobs_ready():
    if not _job_store or not _job_service:
        raise HTTPException(503, "Job monitor not initialized")


# ─── Auth ─────────────────────────────────────────────────────────────────────

JWT_SECRET_KEY = None

def _get_jwt_secret() -> str:
    global JWT_SECRET_KEY
    if JWT_SECRET_KEY is None:
        JWT_SECRET_KEY = get_secret("WEB_JWT_SECRET")
        if not JWT_SECRET_KEY:
            import secrets as _sec
            JWT_SECRET_KEY = _sec.token_hex(32)
            set_secret("WEB_JWT_SECRET", JWT_SECRET_KEY)
    return JWT_SECRET_KEY


def _create_token() -> str:
    cfg = get_config()
    payload = {
        "sub": "admin",
        "exp": datetime.now(timezone.utc) + timedelta(hours=cfg.web.jwt_expiry_hours),
    }
    return jwt.encode(payload, _get_jwt_secret(), algorithm="HS256")


def _verify_token(token: str) -> bool:
    try:
        jwt.decode(token, _get_jwt_secret(), algorithms=["HS256"])
        return True
    except Exception:
        return False


async def require_auth(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
) -> None:
    if not credentials or not _verify_token(credentials.credentials):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Unauthorized")


# ─── Auth endpoints ───────────────────────────────────────────────────────────

@app.post("/api/auth/login")
async def login(request: Request, body: dict):
    """Login with web password to get JWT."""
    client_ip = request.client.host if request.client else "unknown"

    # Brute-force protection: reject IPs that have failed too many times recently
    if not _check_login_rate(client_ip):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many failed attempts. Try again in {_LOGIN_LOCKOUT_SECONDS // 60} minutes.",
        )

    password = get_secret("WEB_PASSWORD")
    if not password:
        raise HTTPException(400, "Web password not set. Run: helix secrets set WEB_PASSWORD <pass>")

    provided = body.get("password", "")
    # Constant-time comparison to prevent timing attacks
    if not hmac.compare_digest(provided.encode(), password.encode()):
        _record_login_failure(client_ip)
        raise HTTPException(401, "Invalid password")

    return {"token": _create_token(), "expires_in": get_config().web.jwt_expiry_hours * 3600}


# ─── Health ───────────────────────────────────────────────────────────────────

@app.get("/health")
async def health():
    """Lightweight health check — returns minimal info to unauthenticated callers."""
    return {"status": "ok"}


@app.get("/api/status", dependencies=[Depends(require_auth)])
async def api_status():
    """Authenticated operational status — includes session count and active channels."""
    cfg = get_config()
    sessions = []
    if _session_manager:
        try:
            sessions = await _session_manager.list_sessions()
        except Exception:
            pass
    return {
        "status": "ok",
        "uptime": int(time.time() - _START_TIME),
        "sessions": len(sessions),
        "channels": [
            c for c, enabled in [
                ("discord", cfg.discord.enabled),
                ("telegram", cfg.telegram.enabled),
            ] if enabled
        ],
    }

_START_TIME = time.time()


# ─── Sessions API ─────────────────────────────────────────────────────────────

@app.get("/api/sessions", dependencies=[Depends(require_auth)])
async def list_sessions():
    if not _session_manager:
        return []
    return await _session_manager.list_sessions()


@app.delete("/api/sessions/{channel}/{peer}", dependencies=[Depends(require_auth)])
async def reset_session(channel: str, peer: str):
    if not _session_manager:
        raise HTTPException(404, "Session manager not running")
    await _session_manager.reset_session(channel, peer)
    return {"status": "reset"}


@app.post("/api/sessions/{channel}/{peer}/model", dependencies=[Depends(require_auth)])
async def set_session_model(channel: str, peer: str, body: dict):
    """Switch the model for a session. Clears claude_session_id so next turn starts fresh."""
    if not _session_manager:
        raise HTTPException(404, "Session manager not running")
    model_alias = body.get("model", "")
    cfg = get_config()
    try:
        model_id = cfg.models.resolve(model_alias)
    except ValueError:
        raise HTTPException(400, f"Unknown model: {model_alias}")
    session = await _session_manager.get_or_create(channel, peer)
    await _session_manager.set_model(session["session_id"], model_id)
    return {"status": "switched", "model": model_id}


@app.get("/api/sessions/{session_id}/transcript", dependencies=[Depends(require_auth)])
async def get_transcript(session_id: str):
    if not _session_manager:
        raise HTTPException(404, "Session manager not running")
    # Validate session_id is a well-formed UUID4 to prevent path traversal
    import uuid as _uuid
    try:
        _uuid.UUID(session_id, version=4)
    except ValueError:
        raise HTTPException(400, "Invalid session ID format")
    messages = await _session_manager.async_read_transcript(session_id)
    return {"session_id": session_id, "messages": messages}


# ─── Memory API ───────────────────────────────────────────────────────────────

@app.get("/api/memory/today", dependencies=[Depends(require_auth)])
async def get_today_memory():
    cfg = get_config()
    tz = zoneinfo.ZoneInfo(cfg.timezone)
    today = datetime.now(tz).strftime("%Y-%m-%d")
    path = Path(cfg.workspace_path) / "memory" / f"{today}.md"
    if not path.exists():
        return {"date": today, "content": "", "exists": False}
    return {"date": today, "content": path.read_text(), "exists": True}


@app.get("/api/memory/files", dependencies=[Depends(require_auth)])
async def list_memory_files():
    cfg = get_config()
    memory_dir = Path(cfg.workspace_path) / "memory"
    if not memory_dir.exists():
        return []
    files = sorted(memory_dir.glob("*.md"), reverse=True)
    return [{"name": f.name, "size": f.stat().st_size, "modified": f.stat().st_mtime} for f in files[:30]]



@app.get("/api/memory/long-term", dependencies=[Depends(require_auth)])
async def get_long_term_memory():
    cfg = get_config()
    path = Path(cfg.workspace_path) / "MEMORY.md"
    if not path.exists():
        return {"content": "", "exists": False}
    return {"content": path.read_text(), "exists": True}


_MEMORY_MAX_BYTES = 64 * 1024  # 64 KB hard cap

@app.put("/api/memory/long-term", dependencies=[Depends(require_auth)])
async def update_long_term_memory(body: dict):
    cfg = get_config()
    path = Path(cfg.workspace_path) / "MEMORY.md"
    content = body.get("content", "")
    if len(content.encode("utf-8")) > _MEMORY_MAX_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"Content exceeds {_MEMORY_MAX_BYTES // 1024} KB limit.",
        )
    path.write_text(content, encoding="utf-8")
    return {"status": "saved"}


# ─── Config API ───────────────────────────────────────────────────────────────

@app.get("/api/config", dependencies=[Depends(require_auth)])
async def get_cfg():
    cfg = get_config()
    data = cfg.model_dump()
    return data


@app.put("/api/config/discord", dependencies=[Depends(require_auth)])
async def update_discord_config(body: dict):
    cfg = get_config()
    if "enabled" in body:
        cfg.discord.enabled = bool(body["enabled"])
    if "allowed_users" in body:
        cfg.discord.allowed_users = body["allowed_users"]
    if "mention_only" in body:
        cfg.discord.mention_only = bool(body["mention_only"])
    save_config(cfg)
    return {"status": "saved"}


@app.put("/api/config/telegram", dependencies=[Depends(require_auth)])
async def update_telegram_config(body: dict):
    cfg = get_config()
    if "enabled" in body:
        cfg.telegram.enabled = bool(body["enabled"])
    if "allowed_users" in body:
        cfg.telegram.allowed_users = body["allowed_users"]
    save_config(cfg)
    return {"status": "saved"}


@app.post("/api/config/models/add", dependencies=[Depends(require_auth)])
async def add_model(body: dict):
    from core.config import ModelEntry
    cfg = get_config()
    model_id = body.get("id", "")
    model_alias = body.get("alias", "")
    if not _MODEL_ID_RE.match(model_id):
        raise HTTPException(422, "Invalid model id: must match [a-zA-Z0-9._:-]{1,100}")
    if not _MODEL_ID_RE.match(model_alias):
        raise HTTPException(422, "Invalid model alias: must match [a-zA-Z0-9._:-]{1,100}")
    entry = ModelEntry(
        id=model_id,
        alias=model_alias,
        tier=body.get("tier", "balanced"),
        description=body.get("description", ""),
    )
    # Remove existing with same alias
    cfg.models.roster = [m for m in cfg.models.roster if m.alias != entry.alias and m.id != entry.id]
    cfg.models.roster.append(entry)
    save_config(cfg)
    return {"status": "added", "model": entry.model_dump()}


# ─── Task Queue API ───────────────────────────────────────────────────────────

@app.get("/api/queue", dependencies=[Depends(require_auth)])
async def list_queue(limit: int = 30):
    if not _queue_manager:
        raise HTTPException(503, "Task queue not running")
    limit = min(max(limit, 1), 100)
    tasks = await _queue_manager.list_tasks(limit=limit)
    depth = await _queue_manager.queue_depth()
    return {"tasks": tasks, "depth": depth}


@app.post("/api/queue", dependencies=[Depends(require_auth)])
async def enqueue_task(body: dict):
    if not _queue_manager:
        raise HTTPException(503, "Task queue not running")
    prompt = (body.get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(400, "prompt is required")
    model = body.get("model") or None
    task = await _queue_manager.add_task(prompt, "web", "admin", model)
    if task is None:
        raise HTTPException(429, "Queue is full (max 50 pending tasks)")
    return task


@app.delete("/api/queue/done", dependencies=[Depends(require_auth)])
async def clear_queue_done():
    if not _queue_manager:
        raise HTTPException(503, "Task queue not running")
    n = await _queue_manager.clear_done()
    return {"cleared": n}


@app.delete("/api/queue/{task_id}", dependencies=[Depends(require_auth)])
async def cancel_queue_task(task_id: str):
    if not _queue_manager:
        raise HTTPException(503, "Task queue not running")
    ok = await _queue_manager.cancel_task(task_id)
    if not ok:
        raise HTTPException(404, "Task not found or not cancellable (may be running/done)")
    return {"status": "cancelled"}


@app.get("/api/queue/{task_id}", dependencies=[Depends(require_auth)])
async def get_queue_task(task_id: str):
    if not _queue_manager:
        raise HTTPException(503, "Task queue not running")
    task = await _queue_manager.get_task(task_id)
    if not task:
        raise HTTPException(404, "Task not found")
    return task


# ─── Notifications Config API ─────────────────────────────────────────────────

@app.get("/api/config/notifications", dependencies=[Depends(require_auth)])
async def get_notifications_config():
    cfg = get_config()
    return cfg.notifications.model_dump()


@app.put("/api/config/notifications", dependencies=[Depends(require_auth)])
async def update_notifications_config(body: dict):
    cfg = get_config()
    if "enabled" in body:
        cfg.notifications.enabled = bool(body["enabled"])
    if "discord_user_id" in body:
        cfg.notifications.discord_user_id = str(body["discord_user_id"]).strip()
    if "telegram_user_id" in body:
        try:
            cfg.notifications.telegram_user_id = int(body["telegram_user_id"])
        except (ValueError, TypeError):
            raise HTTPException(400, "telegram_user_id must be an integer")
    save_config(cfg)
    return {"status": "saved"}


# ─── Crons API ────────────────────────────────────────────────────────────────

def _cron_next_run(cron_id: str) -> Optional[str]:
    """Get next scheduled run time for a cron job from APScheduler."""
    if not _scheduler:
        return None
    job = _scheduler.get_job(f"cron_{cron_id}")
    if job and job.next_run_time:
        return job.next_run_time.isoformat()
    return None


@app.get("/api/crons", dependencies=[Depends(require_auth)])
async def list_crons():
    cfg = get_config()
    return [
        {**c.model_dump(), "next_run": _cron_next_run(c.id)}
        for c in cfg.crons
    ]


@app.post("/api/crons", dependencies=[Depends(require_auth)])
async def create_cron(body: dict):
    from core.config import CronJob
    from apscheduler.triggers.cron import CronTrigger

    name = (body.get("name") or "").strip()
    schedule = (body.get("schedule") or "").strip()
    prompt = (body.get("prompt") or "").strip()
    if not name or not schedule or not prompt:
        raise HTTPException(400, "name, schedule, and prompt are required")

    # Validate the cron expression before saving
    cfg = get_config()
    try:
        trigger = CronTrigger.from_crontab(schedule, timezone=cfg.timezone)
    except Exception as e:
        raise HTTPException(400, f"Invalid cron expression: {e}")

    cfg = get_config()
    cron = CronJob(
        name=name,
        schedule=schedule,
        prompt=prompt,
        enabled=bool(body.get("enabled", True)),
        model=body.get("model") or None,
    )
    cfg.crons.append(cron)
    save_config(cfg)

    if _scheduler and cron.enabled:
        _scheduler.add_job(
            _execute_cron,
            trigger,
            id=f"cron_{cron.id}",
            args=[cron.id],
        )

    return {**cron.model_dump(), "next_run": _cron_next_run(cron.id)}


@app.delete("/api/crons/{cron_id}", dependencies=[Depends(require_auth)])
async def delete_cron(cron_id: str):
    cfg = get_config()
    if not any(c.id == cron_id for c in cfg.crons):
        raise HTTPException(404, "Cron not found")
    cfg.crons = [c for c in cfg.crons if c.id != cron_id]
    save_config(cfg)
    if _scheduler:
        job = _scheduler.get_job(f"cron_{cron_id}")
        if job:
            job.remove()
    return {"status": "deleted"}


@app.patch("/api/crons/{cron_id}/toggle", dependencies=[Depends(require_auth)])
async def toggle_cron(cron_id: str):
    from apscheduler.triggers.cron import CronTrigger
    cfg = get_config()
    cron = next((c for c in cfg.crons if c.id == cron_id), None)
    if not cron:
        raise HTTPException(404, "Cron not found")

    cron.enabled = not cron.enabled
    save_config(cfg)

    if _scheduler:
        job = _scheduler.get_job(f"cron_{cron_id}")
        if cron.enabled and not job:
            try:
                trigger = CronTrigger.from_crontab(cron.schedule, timezone=get_config().timezone)
                _scheduler.add_job(
                    _execute_cron,
                    trigger,
                    id=f"cron_{cron_id}",
                    args=[cron_id],
                )
            except Exception as e:
                logger.warning(f"Failed to re-schedule cron {cron.name}: {e}")
        elif not cron.enabled and job:
            job.remove()

    return {"status": "ok", "enabled": cron.enabled, "next_run": _cron_next_run(cron_id)}


@app.post("/api/crons/{cron_id}/run", dependencies=[Depends(require_auth)])
async def run_cron_now(cron_id: str):
    cfg = get_config()
    cron = next((c for c in cfg.crons if c.id == cron_id), None)
    if not cron:
        raise HTTPException(404, "Cron not found")
    if not _agent_loop:
        raise HTTPException(503, "Agent loop not running")
    asyncio.create_task(_execute_cron(cron_id))
    return {"status": "triggered"}


async def _execute_cron(cron_id: str):
    """Execute a cron job by ID. Used by APScheduler and the 'run now' endpoint."""
    from core.config import load_config, save_config as _save

    cfg = load_config(force_reload=True)
    tz = zoneinfo.ZoneInfo(cfg.timezone)
    cron = next((c for c in cfg.crons if c.id == cron_id), None)
    if not cron or not cron.enabled:
        return

    logger.info(f"Running cron job: {cron.name} ({cron_id})")
    if not _agent_loop:
        logger.warning("Agent loop not available for cron execution")
        return

    result = await _agent_loop.run_cron(cron.id, cron.name, cron.prompt, cron.model)
    if result:
        logger.info(f"Cron [{cron.name}]: {result[:200]}")

    # Update last_run (re-load to avoid overwriting concurrent writes)
    cfg2 = load_config(force_reload=True)
    cron2 = next((c for c in cfg2.crons if c.id == cron_id), None)
    if cron2:
        cron2.last_run = datetime.now(tz).isoformat()
        _save(cfg2)


# ─── Jobs API ────────────────────────────────────────────────────────────────

@app.get("/api/jobs", dependencies=[Depends(require_auth)])
async def list_jobs(company: int | None = None, min_score: int | None = None,
                    user_state: str | None = None, include_closed: bool = False,
                    limit: int = 100, offset: int = 0):
    _jobs_ready()
    limit = min(max(limit, 1), 500)
    jobs = await _job_store.list_jobs(company, user_state, include_closed, limit, offset, min_score)
    return jobs


@app.get("/api/jobs/status", dependencies=[Depends(require_auth)])
async def jobs_status():
    _jobs_ready()
    from core.jobs.matcher import (
        SAFE_BACKENDS, _BACKENDS, PROMPT_VERSION, get_inputs_hash,
        load_gemma_hybrid_prompt,
    )
    cfg = get_config()
    scheduled = _scheduler.get_job("job_monitor") if _scheduler else None

    current_hash = get_inputs_hash(cfg.jobs.resume_path, cfg.jobs.preferences_path)
    stale_scores = 0
    if current_hash:
        stale_scores = await _job_store.count_stale_scores(
            current_hash, PROMPT_VERSION, cfg.jobs.rescore_min_score)

    recent_runs = await _job_store.get_recent_runs(10)
    last_run = recent_runs[0] if recent_runs else None

    if cfg.jobs.hybrid_enabled and current_hash:
        _, local_prompt_version = load_gemma_hybrid_prompt()
        pending = await _job_store.hybrid_pending_jobs(
            10000,
            f"ollama:{cfg.jobs.hybrid_local_model}",
            local_prompt_version,
            current_hash,
            cfg.jobs.hybrid_escalation_threshold,
            us_only=cfg.jobs.us_only,
        )
    else:
        pending = await _job_store.unscored_jobs(10000, us_only=cfg.jobs.us_only)

    return {"enabled": cfg.jobs.enabled, "schedule": cfg.jobs.schedule,
            "next_run": scheduled.next_run_time.isoformat() if scheduled and scheduled.next_run_time else None,
            "last_run": last_run, "running": _job_service.running,
            "recent_runs": recent_runs, "stale_scores": stale_scores,
            "companies": await _job_store.list_companies(),
            "unscored": len(pending),
            "safe_backends": sorted(SAFE_BACKENDS),
            "blocked_backends": sorted(set(_BACKENDS) - SAFE_BACKENDS)}


@app.get("/api/jobs/settings", dependencies=[Depends(require_auth)])
async def get_jobs_settings():
    from core.jobs.adapters import ADAPTERS
    from core.jobs.matcher import SAFE_BACKENDS
    cfg = get_config()
    return {**cfg.jobs.model_dump(), "adapters": sorted(ADAPTERS),
            "backends": sorted(SAFE_BACKENDS)}


@app.put("/api/jobs/settings", dependencies=[Depends(require_auth)])
async def put_jobs_settings(body: dict):
    from apscheduler.triggers.cron import CronTrigger
    from core.jobs.matcher import SAFE_BACKENDS
    cfg = get_config()

    # Merge payload
    if "enabled" in body and not isinstance(body["enabled"], bool):
        raise HTTPException(422, "enabled must be a boolean")
    if "us_only" in body and not isinstance(body["us_only"], bool):
        raise HTTPException(422, "us_only must be a boolean")
    if "hybrid_enabled" in body and not isinstance(body["hybrid_enabled"], bool):
        raise HTTPException(422, "hybrid_enabled must be a boolean")
    for key in ("schedule", "scorer_backend", "scorer_model", "resume_path",
                "hybrid_local_model"):
        if key in body and not isinstance(body[key], str):
            raise HTTPException(422, f"{key} must be a string")
    # Genuine ints only — bool is an int subclass, and int(...) would silently
    # accept "55" or truncate 55.9 (0.5 would even disable near-misses).
    for key in ("score_threshold", "max_scored_per_run", "near_miss_threshold",
                "scorer_concurrency", "rescore_min_score",
                "hybrid_escalation_threshold", "hybrid_local_concurrency"):
        if key in body and type(body[key]) is not int:
            raise HTTPException(422, f"{key} must be an integer")
    schedule = str(body.get("schedule", cfg.jobs.schedule)).strip()
    enabled = bool(body.get("enabled", cfg.jobs.enabled))
    score_threshold = body.get("score_threshold", cfg.jobs.score_threshold)
    max_scored_per_run = body.get("max_scored_per_run", cfg.jobs.max_scored_per_run)
    near_miss_threshold = body.get("near_miss_threshold", cfg.jobs.near_miss_threshold)
    scorer_concurrency = body.get("scorer_concurrency", getattr(cfg.jobs, "scorer_concurrency", 3))
    us_only = bool(body.get("us_only", cfg.jobs.us_only))
    rescore_min_score = body.get("rescore_min_score", cfg.jobs.rescore_min_score)
    scorer_backend = str(body.get("scorer_backend", cfg.jobs.scorer_backend)).strip()
    scorer_model = str(body.get("scorer_model", cfg.jobs.scorer_model)).strip()
    resume_path = str(body.get("resume_path", cfg.jobs.resume_path)).strip()
    hybrid_enabled = bool(body.get("hybrid_enabled", cfg.jobs.hybrid_enabled))
    hybrid_local_model = str(body.get(
        "hybrid_local_model", cfg.jobs.hybrid_local_model)).strip()
    hybrid_escalation_threshold = body.get(
        "hybrid_escalation_threshold", cfg.jobs.hybrid_escalation_threshold)
    hybrid_local_concurrency = body.get(
        "hybrid_local_concurrency", cfg.jobs.hybrid_local_concurrency)

    # Validate
    try:
        trigger = CronTrigger.from_crontab(schedule, timezone=cfg.timezone)
    except Exception as exc:
        raise HTTPException(422, f"Invalid cron expression: {exc}")

    if not (0 <= score_threshold <= 100):
        raise HTTPException(422, "score_threshold must be between 0 and 100")
    if near_miss_threshold != 0:
        if not (0 < near_miss_threshold < score_threshold):
            raise HTTPException(422, "near_miss_threshold must be 0 or strictly between 0 and score_threshold")
    if not (1 <= max_scored_per_run <= 500):
        raise HTTPException(422, "max_scored_per_run must be between 1 and 500")
    if not (1 <= scorer_concurrency <= 10):
        raise HTTPException(422, "scorer_concurrency must be between 1 and 10")
    if not (0 <= rescore_min_score <= 100):
        raise HTTPException(422, "rescore_min_score must be between 0 and 100")
    if not (0 <= hybrid_escalation_threshold <= 100):
        raise HTTPException(422, "hybrid_escalation_threshold must be between 0 and 100")
    if not (1 <= hybrid_local_concurrency <= 10):
        raise HTTPException(422, "hybrid_local_concurrency must be between 1 and 10")
    if scorer_backend not in SAFE_BACKENDS:
        raise HTTPException(422, f"scorer_backend must be one of {sorted(SAFE_BACKENDS)}")
    if not scorer_model:
        raise HTTPException(422, "scorer_model cannot be empty")
    if not resume_path:
        raise HTTPException(422, "resume_path cannot be empty")
    if not hybrid_local_model:
        raise HTTPException(422, "hybrid_local_model cannot be empty")
    if hybrid_enabled and scorer_backend != "claude":
        raise HTTPException(422, "hybrid scoring requires scorer_backend='claude'")

    cfg.jobs.schedule = schedule
    cfg.jobs.enabled = enabled
    cfg.jobs.score_threshold = score_threshold
    cfg.jobs.near_miss_threshold = near_miss_threshold
    cfg.jobs.scorer_concurrency = scorer_concurrency
    cfg.jobs.us_only = us_only
    cfg.jobs.rescore_min_score = rescore_min_score
    cfg.jobs.max_scored_per_run = max_scored_per_run
    cfg.jobs.scorer_backend = scorer_backend
    cfg.jobs.scorer_model = scorer_model
    cfg.jobs.resume_path = resume_path
    cfg.jobs.hybrid_enabled = hybrid_enabled
    cfg.jobs.hybrid_local_model = hybrid_local_model
    cfg.jobs.hybrid_escalation_threshold = hybrid_escalation_threshold
    cfg.jobs.hybrid_local_concurrency = hybrid_local_concurrency
    save_config(cfg)
    if _scheduler:
        if _scheduler.get_job("job_monitor"):
            _scheduler.remove_job("job_monitor")
        if cfg.jobs.enabled:
            # Keep in sync with main.py registration — 20h grace so a sleeping
            # laptop still fires the missed daily run after waking.
            _scheduler.add_job(_job_service.run, trigger, id="job_monitor", max_instances=1,
                               coalesce=True, misfire_grace_time=20 * 3600, replace_existing=True)
    return {"next_run": (await jobs_status())["next_run"]}


@app.get("/api/jobs/companies", dependencies=[Depends(require_auth)])
async def list_job_companies():
    _jobs_ready()
    return await _job_store.list_companies()


@app.post("/api/jobs/companies", dependencies=[Depends(require_auth)])
async def add_job_company(body: dict):
    import httpx
    from core.jobs.adapters import get_adapter
    _jobs_ready()
    try:
        adapter = get_adapter(body["adapter"])
        config = adapter.config_schema(body.get("adapter_config", {}))
        async with httpx.AsyncClient() as client:
            result = await adapter.fetch(config, client)
    except (KeyError, ValueError) as exc:
        raise HTTPException(422, str(exc))
    except Exception as exc:
        raise HTTPException(422, f"Test fetch failed: {exc}")
    company_id = await _job_store.upsert_company(body.get("name", "").strip(), body["adapter"], config)
    for job in result.jobs: job.company_id = company_id
    await _job_store.sync_jobs(company_id, result)
    return {"id": company_id}


@app.patch("/api/jobs/companies/{company_id}", dependencies=[Depends(require_auth)])
async def update_job_company(company_id: int, body: dict):
    _jobs_ready()
    try:
        await _job_store.update_company(company_id, **body)
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    return {"status": "ok"}


@app.delete("/api/jobs/companies/{company_id}", dependencies=[Depends(require_auth)])
async def delete_job_company(company_id: int):
    _jobs_ready(); await _job_store.delete_company(company_id); return {"status": "deleted"}


@app.post("/api/jobs/run", dependencies=[Depends(require_auth)])
async def run_jobs_now():
    _jobs_ready()
    if not _job_service.start("manual"):
        raise HTTPException(409, "run already in progress")
    return {"started": True}


@app.get("/api/jobs/{job_id:int}", dependencies=[Depends(require_auth)])
async def get_job(job_id: int):
    _jobs_ready(); job = await _job_store.get_job(job_id)
    if not job: raise HTTPException(404, "Job not found")
    return job


@app.patch("/api/jobs/{job_id:int}/state", dependencies=[Depends(require_auth)])
async def set_job_state(job_id: int, body: dict):
    _jobs_ready(); state = body.get("state")
    if state not in {"new", "interested", "dismissed", "applied"}: raise HTTPException(422, "Invalid state")
    if not await _job_store.get_job(job_id): raise HTTPException(404, "Job not found")
    await _job_store.set_user_state(job_id, state); return {"status": "ok"}


@app.post("/api/jobs/rescore", dependencies=[Depends(require_auth)])
async def rescore_stale_jobs():
    _jobs_ready()
    from core.jobs.matcher import PROMPT_VERSION, get_inputs_hash
    cfg = get_config()
    current_hash = get_inputs_hash(cfg.jobs.resume_path, cfg.jobs.preferences_path)
    if not current_hash:
        raise HTTPException(422, "Resume not found")

    reset_count = await _job_store.reset_stale_scores(
        current_hash, PROMPT_VERSION, cfg.jobs.rescore_min_score)
    if reset_count > 0 and not _job_service.running:
        _job_service.start("manual")

    return {"reset_count": reset_count}


# ─── Snapshot API ────────────────────────────────────────────────────────────

@app.post("/api/sessions/{channel}/{peer}/snapshot", dependencies=[Depends(require_auth)])
async def take_snapshot(channel: str, peer: str):
    """Write a detailed memory snapshot of the current session to today's daily log.
    Session is left completely untouched — no compaction, no context loss."""
    if not _session_manager:
        raise HTTPException(404, "Session manager not running")
    if not _agent_loop:
        raise HTTPException(503, "Agent loop not running")

    cfg = get_config()
    tz = zoneinfo.ZoneInfo(cfg.timezone)
    today = datetime.now(tz).strftime("%Y-%m-%d")
    ts = datetime.now(tz).strftime("%H:%M")

    session = await _session_manager.get_or_create(channel, peer)
    session_id = session["session_id"]
    messages = await _session_manager.async_read_transcript(session_id)

    if not messages:
        return {"status": "empty", "message": "No conversation to snapshot."}

    # Build a plain-text transcript for the summarization prompt
    transcript_text = "\n\n".join(
        f"[{m['role'].upper()}]: {m['content']}" for m in messages
    )

    snapshot_prompt = (
        "You are writing a detailed memory entry for a personal AI agent's daily log. "
        "Below is a conversation transcript. Your job is to produce a thorough, structured "
        "summary that captures: key topics discussed, decisions made, tasks completed, "
        "important facts or preferences shared by the user, any follow-up items, and "
        "anything the agent should remember for future conversations. "
        "Write in past tense, third-person style (e.g. 'User asked about...', 'Agent explained...'). "
        "Be detailed — this entry replaces the agent's in-context memory before a compaction. "
        "Do NOT include any preamble like 'Here is the summary'. Just the memory entry.\n\n"
        f"TRANSCRIPT:\n{transcript_text}"
    )

    # Use the compaction model (haiku) to write the snapshot
    from core.cli_backend import call_claude
    compaction_model = cfg.models.compaction_id
    summary, _, _ = await call_claude(
        model=compaction_model,
        system="You are an expert at writing detailed memory entries for AI agent logs.",
        user_message=snapshot_prompt,
        is_new_session=False,
    )

    if not summary:
        raise HTTPException(500, "Snapshot generation returned empty response")

    # Append to today's daily memory file
    memory_dir = Path(cfg.workspace_path) / "memory"
    memory_dir.mkdir(parents=True, exist_ok=True)
    memory_path = memory_dir / f"{today}.md"

    entry = f"\n\n---\n\n## 📸 Session Snapshot [{ts}]\n\n{summary.strip()}\n"
    with open(memory_path, "a", encoding="utf-8") as f:
        f.write(entry)

    logger.info(f"Snapshot written to {memory_path}")
    return {"status": "ok", "message": f"Snapshot saved to memory/{today}.md", "date": today}


# ─── Logs API ─────────────────────────────────────────────────────────────────

@app.get("/api/logs/audit", dependencies=[Depends(require_auth)])
async def get_audit_logs(lines: int = 100):
    lines = min(max(lines, 1), 1000)  # Cap to prevent memory abuse
    audit_path = Path.home() / ".helix" / "logs" / "audit.log"
    if not audit_path.exists():
        return {"lines": []}
    with open(audit_path, "r") as f:
        all_lines = f.readlines()
    recent = all_lines[-lines:]
    parsed = []
    for line in recent:
        try:
            parsed.append(json.loads(line.strip()))
        except Exception:
            parsed.append({"raw": line.strip()})
    return {"lines": parsed}


@app.get("/api/logs/operational", dependencies=[Depends(require_auth)])
async def get_op_logs(lines: int = 100):
    lines = min(max(lines, 1), 1000)  # Cap to prevent memory abuse
    op_path = Path.home() / ".helix" / "logs" / "helix.log"
    if not op_path.exists():
        return {"lines": []}
    with open(op_path, "r") as f:
        all_lines = f.readlines()
    return {"lines": all_lines[-lines:]}


# ─── Skills API ───────────────────────────────────────────────────────────────

class SkillCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=2000)
    content: str = Field(default="", max_length=512 * 1024)


class SkillWriteRequest(BaseModel):
    content: str = Field(max_length=512 * 1024)

@app.get("/api/skills", dependencies=[Depends(require_auth)])
async def skills_list_api():
    cfg = get_config()
    try:
        return {"skills": list_skills(cfg.workspace_path)}
    except ValueError as e:
        raise HTTPException(422, str(e))


@app.get("/api/skills/{skill_id}", dependencies=[Depends(require_auth)])
async def skills_get_api(skill_id: str):
    cfg = get_config()
    try:
        return read_skill(cfg.workspace_path, skill_id)
    except FileNotFoundError:
        raise HTTPException(404, "Skill not found")
    except ValueError as e:
        raise HTTPException(422, str(e))


@app.post("/api/skills", dependencies=[Depends(require_auth)])
async def skills_create_api(body: SkillCreateRequest):
    cfg = get_config()
    name = body.name.strip()
    description = body.description.strip()
    content = body.content
    if not name:
        raise HTTPException(400, "name is required")
    try:
        return create_skill(cfg.workspace_path, name=name, description=description, content=content)
    except FileExistsError:
        raise HTTPException(409, "Skill already exists")
    except ValueError as e:
        raise HTTPException(422, str(e))


@app.put("/api/skills/{skill_id}", dependencies=[Depends(require_auth)])
async def skills_save_api(skill_id: str, body: SkillWriteRequest):
    cfg = get_config()
    try:
        return write_skill(cfg.workspace_path, skill_id, body.content)
    except FileNotFoundError:
        raise HTTPException(404, "Skill not found")
    except ValueError as e:
        raise HTTPException(422, str(e))


# ─── File Browser API ─────────────────────────────────────────────────────────

_FILE_MAX_BYTES = 512 * 1024  # 512 KB cap for reads/writes
_TREE_MAX_NODES = 500         # cap total nodes in tree response


def _resolve_workspace_path(cfg, rel_path: str) -> Path:
    """Resolve *rel_path* relative to workspace_path. Raises 400 on traversal."""
    workspace = Path(cfg.workspace_path).resolve()
    if not rel_path or not rel_path.strip("/"):
        return workspace
    if "\x00" in rel_path:
        raise HTTPException(400, "Invalid path")
    resolved = (workspace / rel_path).resolve()
    try:
        resolved.relative_to(workspace)
    except ValueError:
        raise HTTPException(400, "Path outside workspace")
    return resolved


def _build_tree(workspace: Path) -> dict:
    """Return a nested dict representing the workspace file tree."""
    counter = [0]

    def _walk(path: Path) -> Optional[dict]:
        if counter[0] >= _TREE_MAX_NODES:
            return None
        counter[0] += 1
        rel = path.relative_to(workspace)
        rel_str = "" if str(rel) == "." else str(rel)

        if path.is_symlink():
            return None  # skip symlinks to prevent potential workspace escape

        if path.is_dir():
            children = []
            try:
                entries = sorted(
                    path.iterdir(),
                    key=lambda p: (p.is_file(), p.name.lower()),
                )
                for entry in entries:
                    if counter[0] >= _TREE_MAX_NODES:
                        break
                    child = _walk(entry)
                    if child:
                        children.append(child)
            except PermissionError:
                pass
            return {"name": path.name, "type": "dir", "path": rel_str, "children": children}
        else:
            try:
                size = path.stat().st_size
            except OSError:
                size = 0
            return {"name": path.name, "type": "file", "path": rel_str, "size": size}

    workspace.mkdir(parents=True, exist_ok=True)
    return _walk(workspace) or {"name": workspace.name, "type": "dir", "path": "", "children": []}


@app.get("/api/files/tree", dependencies=[Depends(require_auth)])
async def files_tree():
    """Return the workspace file tree."""
    cfg = get_config()
    return _build_tree(Path(cfg.workspace_path).resolve())


@app.get("/api/files/read", dependencies=[Depends(require_auth)])
async def files_read(path: str = ""):
    """Read a text file from the workspace."""
    if not path:
        raise HTTPException(400, "path is required")
    cfg = get_config()
    resolved = _resolve_workspace_path(cfg, path)
    if not resolved.exists():
        raise HTTPException(404, "File not found")
    if not resolved.is_file():
        raise HTTPException(400, "Path is not a file")
    size = resolved.stat().st_size
    if size > _FILE_MAX_BYTES:
        raise HTTPException(
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            f"File too large ({size // 1024} KB, max {_FILE_MAX_BYTES // 1024} KB)",
        )
    try:
        content = resolved.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise HTTPException(415, "File appears to be binary and cannot be displayed")
    return {"path": path, "content": content, "size": size}


@app.put("/api/files/write", dependencies=[Depends(require_auth)])
async def files_write(body: dict):
    """Overwrite an existing workspace file."""
    path = (body.get("path") or "").strip()
    content = body.get("content", "")
    if not path:
        raise HTTPException(400, "path is required")
    if len(content.encode("utf-8")) > _FILE_MAX_BYTES:
        raise HTTPException(
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            f"Content too large (max {_FILE_MAX_BYTES // 1024} KB)",
        )
    cfg = get_config()
    resolved = _resolve_workspace_path(cfg, path)
    if not resolved.exists():
        raise HTTPException(404, "File not found — use POST /api/files/create to create new files")
    if not resolved.is_file():
        raise HTTPException(400, "Path is not a file")
    resolved.write_text(content, encoding="utf-8")
    return {"status": "saved", "path": path}


@app.post("/api/files/create", dependencies=[Depends(require_auth)])
async def files_create(body: dict):
    """Create a new file in the workspace."""
    import os as _os
    path = (body.get("path") or "").strip()
    content = body.get("content", "")
    if not path:
        raise HTTPException(400, "path is required")
    if len(content.encode("utf-8")) > _FILE_MAX_BYTES:
        raise HTTPException(
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            f"Content too large (max {_FILE_MAX_BYTES // 1024} KB)",
        )
    cfg = get_config()
    resolved = _resolve_workspace_path(cfg, path)
    if resolved.exists():
        raise HTTPException(409, "File already exists")
    resolved.parent.mkdir(parents=True, exist_ok=True)
    resolved.write_text(content, encoding="utf-8")
    _os.chmod(resolved, 0o600)
    return {"status": "created", "path": path}


@app.delete("/api/files/delete", dependencies=[Depends(require_auth)])
async def files_delete(path: str = ""):
    """Delete a file or directory from the workspace."""
    if not path:
        raise HTTPException(400, "path is required")
    cfg = get_config()
    resolved = _resolve_workspace_path(cfg, path)
    if not resolved.exists():
        raise HTTPException(404, "Path not found")
    workspace = Path(cfg.workspace_path).resolve()
    if resolved == workspace:
        raise HTTPException(400, "Cannot delete the workspace root")
    if resolved.is_dir():
        import shutil as _shutil
        _shutil.rmtree(resolved)
    else:
        resolved.unlink()
    return {"status": "deleted", "path": path}


@app.post("/api/files/mkdir", dependencies=[Depends(require_auth)])
async def files_mkdir(body: dict):
    """Create a new directory in the workspace."""
    path = (body.get("path") or "").strip()
    if not path:
        raise HTTPException(400, "path is required")
    cfg = get_config()
    resolved = _resolve_workspace_path(cfg, path)
    if resolved.exists():
        raise HTTPException(409, "Path already exists")
    resolved.mkdir(parents=True, exist_ok=True)
    return {"status": "created", "path": path}


# ─── WebSocket chat ───────────────────────────────────────────────────────────

@app.websocket("/ws/chat")
async def ws_chat(websocket: WebSocket):
    """Real-time chat via WebSocket."""
    await websocket.accept()

    # Auth via first message
    try:
        auth_msg = await asyncio.wait_for(websocket.receive_json(), timeout=10)
        if not _verify_token(auth_msg.get("token", "")):
            await websocket.send_json({"error": "Unauthorized"})
            await websocket.close()
            return
    except Exception:
        await websocket.close()
        return

    # Per-connection rate limiter
    ws_rate = _WSRateLimiter()

    # Replay the last 30 messages from the web/admin session transcript so the
    # client can repopulate the chat history after a reconnect.
    if _session_manager:
        try:
            session = await _session_manager.get_or_create("web", "admin")
            history = await _session_manager.async_read_transcript(session["session_id"])
            if history:
                tail = history[-30:]
                await websocket.send_json({"type": "history", "messages": tail})
        except Exception as e:
            logger.error(f"WebSocket history replay error: {e}", exc_info=True)

    await websocket.send_json({"status": "connected", "agent": "helix"})

    try:
        while True:
            data = await websocket.receive_json()
            message = data.get("message", "")
            if not message:
                continue

            # Rate limit check
            rate_err = ws_rate.check()
            if rate_err:
                await websocket.send_json({"error": rate_err})
                continue

            # Handle slash commands before passing to agent loop
            if message.startswith("/"):
                responses = []
                async def send_fn(text):
                    responses.append(text)
                    await websocket.send_json({"chunk": text})
                handled = await handle_slash(message, "web", "admin", _session_manager, _agent_loop, send_fn)
                if handled:
                    full = "".join(responses)
                    await websocket.send_json({"done": True, "full_response": full})
                    continue

            # Injection check — mirrors Discord/Telegram adapter behaviour
            clean_message, warnings = sanitize_for_context(message)
            if warnings:
                for w in warnings:
                    logger.warning(f"[INJECTION] WebSocket web/admin: {w}")
                await websocket.send_json({
                    "error": "⚠️ Message blocked: potential prompt injection detected.",
                    "done": True,
                })
                continue

            response_parts = []
            async for chunk in _agent_loop.run("web", "admin", clean_message):
                response_parts.append(chunk)
                await websocket.send_json({"chunk": chunk})

            full = "".join(response_parts)
            await websocket.send_json({"done": True, "full_response": full})

    except WebSocketDisconnect:
        pass
    except Exception as e:
        import traceback
        logger.error(f"WebSocket error: {e}\n{traceback.format_exc()}")


# ─── Static files ─────────────────────────────────────────────────────────────

_STATIC_DIR = Path(__file__).parent / "static"
if _STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")


@app.get("/", response_class=HTMLResponse)
async def dashboard():
    index = _STATIC_DIR / "index.html"
    if index.exists():
        return HTMLResponse(index.read_text())
    return HTMLResponse("<h1>Helix Admin UI</h1><p>Static files not found.</p>")
