"""
Helix — AI Agent Harness
Main entry point. Wires everything together and starts all services.

Usage:
  python main.py                    # Start Helix
  python main.py setup              # First-time setup wizard
  python main.py secrets set KEY V  # Manage secrets
  python main.py secrets list       # List secret keys
"""

import asyncio
import logging
import signal
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

def _get_version() -> str:
    """Derive version from the most recent semantic-version Git tag."""
    import re
    import subprocess
    try:
        tag = subprocess.check_output(
            ["git", "describe", "--tags", "--abbrev=0",
             "--match", "v[0-9]*.[0-9]*.[0-9]*",
             "--match", "[0-9]*.[0-9]*.[0-9]*"],
            cwd=Path(__file__).parent,
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        match = re.fullmatch(r"v?(\d+\.\d+\.\d+)", tag)
        if match:
            return match.group(1)
    except Exception:
        pass
    # Forks and source archives may not have release tags. Preserve the
    # previous commit-message fallback for tagless clones.
    try:
        log = subprocess.check_output(
            ["git", "log", "--format=%s", "-500"],
            cwd=Path(__file__).parent, stderr=subprocess.DEVNULL, text=True,
        )
        for line in log.splitlines():
            match = re.search(r"\bv(\d+\.\d+\.\d+)\b", line)
            if match:
                return match.group(1)
    except (OSError, subprocess.SubprocessError):
        pass
    return "unknown"

VERSION = _get_version()

# ─── Logging setup ────────────────────────────────────────────────────────────

LOG_PATH = Path.home() / ".helix" / "logs" / "helix.log"
LOG_PATH.parent.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(LOG_PATH),
    ],
)
logger = logging.getLogger("helix.main")


# ─── CLI sub-commands ─────────────────────────────────────────────────────────

def _cli_secrets():
    from security.secrets import set_secret, get_secret, delete_secret, list_keys
    args = sys.argv[2:]
    if not args:
        print("Usage: main.py secrets [set KEY VALUE | get KEY | delete KEY | list]")
        return
    cmd = args[0]
    if cmd == "set" and len(args) == 3:
        set_secret(args[1], args[2])
        print(f"✓ Set {args[1]}")
    elif cmd == "get" and len(args) == 2:
        val = get_secret(args[1])
        print(val if val is not None else f"Key '{args[1]}' not found")
    elif cmd == "delete" and len(args) == 2:
        ok = delete_secret(args[1])
        print("Deleted" if ok else "Not found")
    elif cmd == "list":
        keys = list_keys()
        print("\n".join(keys) if keys else "(empty)")
    else:
        print("Unknown secrets command")


def _cli_config():
    """Print current config."""
    from core.config import load_config
    import json
    cfg = load_config()
    print(json.dumps(cfg.model_dump(), indent=2))


# ─── Scheduler helpers ────────────────────────────────────────────────────────

async def _run_heartbeat_job(agent_loop, audit):
    """APScheduler job: run the agent's heartbeat check."""
    try:
        logger.debug("Running heartbeat check...")
        result = await agent_loop.run_heartbeat(channel="heartbeat", peer="heartbeat")
        if result:
            logger.info(f"Heartbeat response: {result[:200]}")
    except Exception as e:
        logger.warning(f"Heartbeat error: {e}")


# ─── Main service ─────────────────────────────────────────────────────────────

async def main():
    logger.info("Helix starting up...")

    from core.config import load_config
    from core.session_manager import SessionManager
    from core.agent_loop import AgentLoop
    from security.auth import AuthManager
    from security.audit import AuditLogger
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from apscheduler.triggers.interval import IntervalTrigger
    from apscheduler.triggers.cron import CronTrigger

    cfg = load_config()

    # ── Core services ───────────────────────────────────────────────────────
    audit = AuditLogger()
    session_manager = SessionManager(agent_id=cfg.agent_id)
    await session_manager.start()
    logger.info(f"Session manager started (agent: {cfg.agent_id})")

    agent_loop = AgentLoop(session_manager=session_manager)
    auth = AuthManager(audit_logger=audit)

    logger.info(f"Agent loop initialized (default model: {cfg.models.default_id})")

    # ── Notification service ────────────────────────────────────────────────
    from core.notification_service import NotificationService
    notification_svc = NotificationService()

    # ── Job monitor ─────────────────────────────────────────────────────────
    from core.jobs.service import JobMonitorService
    from core.jobs.store import JobStore
    job_store = JobStore(Path.home() / ".helix" / "jobs.db")
    await job_store.open()

    async def _jobs_context_note(note: str) -> None:
        # Fresh config each call so a changed notification target applies
        # without a restart (same contract as NotificationService.notify).
        target = load_config().notifications.discord_user_id
        if not target:
            return
        try:
            session = await session_manager.get_or_create(
                channel="discord_dm",
                peer=str(target),
            )
            await session_manager.append_pending_context(session["session_id"], note)
        except Exception as e:
            logger.warning(f"Failed to append jobs context note: {e}")

    job_service = JobMonitorService(
        job_store, load_config, notification_svc, context_note=_jobs_context_note
    )

    # ── Task queue ──────────────────────────────────────────────────────────
    from core.queue_manager import QueueManager
    from channels.slash_commands import set_queue_manager, set_job_store
    queue_manager = QueueManager()
    queue_manager.set_agent_loop(agent_loop)
    queue_manager.set_notification_service(notification_svc)
    await queue_manager.start()
    set_queue_manager(queue_manager)
    logger.info("Task queue started")
    set_job_store(job_store)

    # ── Web Admin UI ────────────────────────────────────────────────────────
    from web.app import app as fastapi_app, init_web, init_jobs_web, _execute_cron
    import uvicorn

    # Scheduler created before init_web so the web API has a reference
    scheduler = AsyncIOScheduler(timezone=cfg.timezone)
    init_web(session_manager, agent_loop, scheduler, queue_manager=queue_manager)
    init_jobs_web(job_store, job_service)

    web_config = uvicorn.Config(
        fastapi_app,
        host=cfg.web.host,
        port=cfg.web.admin_port,
        log_level="warning",
        access_log=False,
    )
    web_server = uvicorn.Server(web_config)

    async def _safe_serve():
        try:
            await web_server.serve()
        except SystemExit:
            logger.error(f"Web UI failed to start — port {cfg.web.admin_port} may be in use")
        except Exception as e:
            logger.error(f"Web UI error: {e}")

    web_task = asyncio.create_task(_safe_serve(), name="helix-web")
    logger.info(f"Web admin UI starting on http://{cfg.web.host}:{cfg.web.admin_port}")

    # ── Channels ────────────────────────────────────────────────────────────
    adapters = []

    if cfg.discord.enabled:
        from channels.discord_adapter import DiscordAdapter
        discord_adapter = DiscordAdapter(
            handler=None,
            auth=auth,
            agent_loop=agent_loop,
            session_manager=session_manager,
            audit_logger=audit,
        )
        await discord_adapter.start()
        adapters.append(discord_adapter)
        notification_svc.register_discord(discord_adapter)
        logger.info("Discord adapter started")
    else:
        logger.info("Discord disabled (set discord.enabled=true in config to enable)")

    if cfg.telegram.enabled:
        from channels.telegram_adapter import TelegramAdapter
        telegram_adapter = TelegramAdapter(
            handler=None,
            auth=auth,
            agent_loop=agent_loop,
            session_manager=session_manager,
            audit_logger=audit,
        )
        await telegram_adapter.start()
        adapters.append(telegram_adapter)
        notification_svc.register_telegram(telegram_adapter)
        logger.info("Telegram adapter started")
    else:
        logger.info("Telegram disabled (set telegram.enabled=true in config to enable)")

    # ── Scheduler: heartbeat + user cron jobs ───────────────────────────────
    first_hb = datetime.now(ZoneInfo(cfg.timezone)) + timedelta(minutes=5)
    scheduler.add_job(
        _run_heartbeat_job,
        IntervalTrigger(minutes=cfg.heartbeat_interval_minutes),
        id="heartbeat",
        next_run_time=first_hb,
        args=[agent_loop, audit],
    )

    for cron in cfg.crons:
        if cron.enabled:
            try:
                scheduler.add_job(
                    _execute_cron,
                    CronTrigger.from_crontab(cron.schedule, timezone=cfg.timezone),
                    id=f"cron_{cron.id}",
                    args=[cron.id],
                )
                logger.info(f"Scheduled cron: {cron.name} ({cron.schedule})")
            except Exception as e:
                logger.warning(f"Failed to schedule cron '{cron.name}': {e}")

    if cfg.jobs.enabled:
        try:
            scheduler.add_job(
                job_service.run,
                CronTrigger.from_crontab(cfg.jobs.schedule, timezone=cfg.timezone),
                id="job_monitor", max_instances=1, coalesce=True,
                misfire_grace_time=20*3600, replace_existing=True,
            )
            logger.info(f"Scheduled job monitor: {cfg.jobs.schedule} ({cfg.timezone})")
        except Exception as e:
            logger.warning(f"Failed to schedule job monitor: {e}")

    scheduler.start()
    logger.info(f"Scheduler started ({len(cfg.crons)} user cron(s) + heartbeat)")
    
    if cfg.jobs.enabled:
        try:
            from datetime import timezone
            recent_runs = await job_store.get_recent_runs(20)
            now_ts = datetime.now(timezone.utc).timestamp()
            last_good_ts = 0
            for r in recent_runs:
                if r["status"] in ("success", "partial"):
                    last_good_ts = max(last_good_ts, datetime.fromisoformat(r["started_at"]).timestamp())
            last_attempt_ts = 0
            if recent_runs:
                last_attempt_ts = datetime.fromisoformat(recent_runs[0]["started_at"]).timestamp()
            
            if now_ts - last_good_ts > 25 * 3600 and now_ts - last_attempt_ts > 2 * 3600:
                logger.info("Starting catch-up job monitor run")
                job_service.start("catchup")
        except Exception as e:
            logger.warning(f"Failed to start catch-up run: {e}")

    logger.info("Helix fully started.")
    logger.info(f"  Admin UI: http://{cfg.web.host}:{cfg.web.admin_port}")

    # ── Wait for shutdown ────────────────────────────────────────────────────
    stop_event = asyncio.Event()

    def _handle_signal(sig):
        logger.info(f"Received signal {sig}, shutting down...")
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, _handle_signal, sig)

    await stop_event.wait()

    # ── Shutdown ─────────────────────────────────────────────────────────────
    logger.info("Shutting down...")
    scheduler.shutdown(wait=False)
    web_server.should_exit = True
    try:
        await asyncio.wait_for(web_task, timeout=5)
    except asyncio.TimeoutError:
        logger.warning("Web UI did not stop in time; cancelling")
    except Exception as e:
        logger.warning(f"Error stopping web UI: {e}")
    try:
        await queue_manager.stop()
    except Exception as e:
        logger.warning(f"Error stopping queue manager: {e}")
    try:
        await job_store.close()
    except Exception as e:
        logger.warning(f"Error closing job store: {e}")
    for adapter in adapters:
        try:
            await adapter.stop()
        except Exception as e:
            logger.warning(f"Error stopping adapter: {e}")
    try:
        await session_manager.stop()
    except Exception:
        pass
    await asyncio.sleep(0.5)
    logger.info("Helix stopped.")


def _ensure_venv():
    """Bootstrap .venv if needed. Uses os.execv to re-exec inside the venv."""
    venv_dir = Path(__file__).parent / ".venv"
    venv_python = venv_dir / "bin" / "python"
    requirements = Path(__file__).parent / "requirements.txt"

    if venv_python.exists():
        if sys.prefix == str(venv_dir):
            return  # Already inside the venv
        print("  Activating virtual environment...")
        import os
        os.execv(str(venv_python), [str(venv_python), *sys.argv])

    # Create venv
    import subprocess
    import os
    print("  Creating virtual environment...")
    result = subprocess.run(
        [sys.executable, "-m", "venv", str(venv_dir)],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        print(f"  Error creating venv: {result.stderr}")
        sys.exit(1)

    # Install requirements
    pip = venv_dir / "bin" / "pip"
    if requirements.exists():
        print("  Installing dependencies (this may take a minute)...")
        result = subprocess.run(
            [str(pip), "install", "-q", "-r", str(requirements)],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            print(f"  Error installing dependencies: {result.stderr[:500]}")
            sys.exit(1)
        print("  Dependencies installed.")

    # Re-exec inside the venv so all imports work
    os.execv(str(venv_python), [str(venv_python), *sys.argv])


if __name__ == "__main__":
    # Bootstrap venv before any project imports
    _ensure_venv()

    if len(sys.argv) > 1:
        cmd = sys.argv[1]
        if cmd == "setup":
            from setup import run_setup
            run_setup()
            sys.exit(0)
        elif cmd == "secrets":
            _cli_secrets()
            sys.exit(0)
        elif cmd == "config":
            _cli_config()
            sys.exit(0)
        elif cmd == "version":
            print(f"Helix {VERSION}")
            sys.exit(0)
        elif cmd == "help":
            print(__doc__)
            sys.exit(0)

    asyncio.run(main())
