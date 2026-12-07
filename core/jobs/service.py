"""Run the job monitor fetch, score, and notification pipeline."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timezone

import httpx

from core.jobs import digest, matcher
from core.jobs.adapters import get_adapter

logger = logging.getLogger("helix.jobs")

ENRICH_MAX_PER_RUN = 10
# Detail fetches per run to re-check open jobs that first-page-only sources
# (Google) no longer list; a job closes after two consecutive "gone" pages.
LIVENESS_MAX_PER_RUN = 50
# Descriptions shorter than this are treated as placeholders worth enriching.
ENRICH_MIN_DESCRIPTION_CHARS = 200


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class JobMonitorService:
    """Coordinates a complete monitor run without overlapping executions."""

    def __init__(self, store, cfg_getter, notifier, context_note=None):
        self.store = store
        self._cfg_getter = cfg_getter
        self._notifier = notifier
        self._context_note = context_note
        self._lock = asyncio.Lock()
        self.last_run: dict | None = None
        self._task: asyncio.Task | None = None

    @property
    def running(self) -> bool:
        return self._lock.locked() or (self._task is not None and not self._task.done())

    def start(self, source: str) -> bool:
        """Atomically claim and spawn a run. Returns False if one is active.

        Synchronous check-then-spawn is race-free on a single event loop;
        `running` covers both the spawned-but-not-started window (_task) and
        the executing window (_lock).
        """
        if self.running:
            return False
        self._task = asyncio.create_task(self._run_locked(source))
        self._task.add_done_callback(self._log_unexpected_failure)
        return True

    async def run(self, source: str = "scheduled") -> dict | None:
        """Run to completion. A scheduled firing that overlaps an active run
        records a 'skipped' row instead of raising (APScheduler would log the
        exception as a job error); other callers get the original exception."""
        if not self.start(source):
            if source == "scheduled":
                await self.store.record_skipped_run(source)
                logger.info("Job monitor firing skipped — a run is already active")
                return None
            raise RuntimeError("run already in progress")
        return await self._task

    @staticmethod
    def _log_unexpected_failure(task: asyncio.Task) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc:
            logger.error("Job monitor run crashed", exc_info=exc)

    async def _run_locked(self, source: str) -> dict:
        async with self._lock:
            return await self._run(source)

    async def _run(self, source: str) -> dict:
        cfg = self._cfg_getter()
        jobs_cfg = cfg.jobs
        summary = {
            "started_at": _now(), "fetched": 0, "new_jobs": 0, "scored": 0,
            "failed": 0, "matched_jobs": 0, "sent": 0, "near_misses_sent": 0,
            "local_scored": 0, "local_rejected": 0, "local_failed": 0,
            "local_cached": 0, "escalated": 0,
            "errors": [], "warnings": [],
        }
        logger.info(f"Job monitor run started (source={source})")
        run_id = await self.store.create_run(source)
        started = datetime.now(timezone.utc)

        fetch_errors = 0
        failed_company_ids: set[int] = set()
        async with httpx.AsyncClient() as client:
            enabled = [c for c in await self.store.list_companies() if c["enabled"]]
            for company in enabled:
                try:
                    adapter = get_adapter(company["adapter"])
                    adapter_cfg = json.loads(company["adapter_config"])
                    result = await adapter.fetch(adapter_cfg, client)
                    for job in result.jobs:
                        job.company_id = company["id"]
                    await self.store.record_fetch(company["id"], ok=True, error=None)
                    summary["fetched"] += 1
                    summary["new_jobs"] += await self.store.sync_jobs(company["id"], result)
                    if result.partial_failure:
                        failed_company_ids.add(company["id"])
                    for warning in result.warnings:
                        message = f"{company['name']}: {warning}"
                        summary["warnings"].append(message)
                        logger.warning(f"Fetch warning — {message}")
                except Exception as exc:
                    fetch_errors += 1
                    failed_company_ids.add(company["id"])
                    message = f"{company['name']}: {exc}"
                    await self.store.record_fetch(company["id"], ok=False, error=message)
                    summary["errors"].append(message)
                    logger.warning(f"Fetch failed — {message}")

            enriched_ids = await self._enrich_descriptions(client, enabled, summary)
            # A failed listing (e.g. 429) refreshed no last_seen_at, so every
            # job would look unlisted; and a job enrich just fetched must not
            # count a second miss in the same run.
            await self._check_unlisted_jobs(
                client, enabled, summary, summary["started_at"],
                skip_job_ids=enriched_ids, skip_company_ids=failed_company_ids)

        try:
            resume_text, prefs_text, combined_hash, warning = await asyncio.to_thread(
                matcher.load_scorer_inputs, jobs_cfg.resume_path, jobs_cfg.preferences_path
            )
            if warning:
                summary["warnings"].append(warning)
                logger.warning(warning)
            if resume_text is None:
                raise OSError("Resume not found")
        except OSError as exc:
            message = f"Resume unavailable: {exc}"
            summary["errors"].append(message)
            logger.warning(message)
        else:
            try:
                resolved_model = cfg.models.resolve(jobs_cfg.scorer_model) if jobs_cfg.scorer_backend == "claude" else jobs_cfg.scorer_model
                if getattr(jobs_cfg, "hybrid_enabled", False):
                    if jobs_cfg.scorer_backend != "claude":
                        raise ValueError("hybrid scoring requires scorer_backend='claude'")
                    score_result = await matcher.score_pending_hybrid(
                        self.store, jobs_cfg, resume_text, prefs_text, combined_hash, resolved_model
                    )
                else:
                    score_result = await matcher.score_pending(
                        self.store, jobs_cfg, resume_text, prefs_text, combined_hash, resolved_model
                    )
                summary["scored"] = score_result["scored"]
                summary["failed"] = score_result["failed"]
                summary["errors"].extend(score_result.get("errors", []))
                summary["warnings"].extend(score_result.get("warnings", []))
                for key in ("local_scored", "local_rejected", "local_failed",
                            "local_cached", "escalated"):
                    summary[key] = score_result.get(key, 0)
                if summary["failed"]:
                    message = f"Scoring failed for {summary['failed']} job(s)"
                    summary["errors"].append(message)
                    logger.warning(message)
            except Exception as exc:
                message = f"Scoring failed: {exc}"
                summary["errors"].append(message)
                logger.warning(message)

        confirmed_candidates = []
        try:
            sent_result = await digest.send_digest(
                self.store, self._notifier, jobs_cfg.score_threshold, jobs_cfg.near_miss_threshold, us_only=jobs_cfg.us_only
            )
            summary["sent"] = sent_result["sent"]
            summary["matched_jobs"] = sent_result["jobs_sent"]
            summary["near_misses_sent"] = sent_result.get("near_misses_sent", 0)
            confirmed_candidates = sent_result.get("confirmed_candidates", [])
            if sent_result.get("failed_chunks"):
                message = f"Digest delivery failed for {sent_result['failed_chunks']} message(s)"
                summary["errors"].append(message)
                logger.warning(message)
        except Exception as exc:
            message = f"Digest failed: {exc}"
            summary["errors"].append(message)
            logger.warning(message)

        # Context note covers every confirmed-sent job (even when other chunks
        # failed), and its own failure must never mark the run unhealthy.
        if confirmed_candidates and self._context_note:
            try:
                lines = [f"[job monitor] digest sent {_now()}:"]
                for c in confirmed_candidates:
                    lines.append(f"#{c['id']} {c.get('title', 'Unknown')} @ {c.get('company_name', 'Unknown')} ({c.get('score', 0)})")
                lines.append("— user replies may reference these #ids; jobs DB: ~/.helix/jobs.db")
                await self._context_note("\n".join(lines))
            except Exception as exc:
                logger.warning(f"Digest context note failed: {exc}")

        if enabled and fetch_errors == len(enabled):
            status = "failed"
        elif summary["errors"]:
            status = "partial"
        else:
            status = "success"
        await self.store.update_run(run_id, status, summary)

        try:
            await self._send_health_alert(run_id, status, summary)
        except Exception as exc:
            logger.warning(f"Health alert failed: {exc}")

        duration = (datetime.now(timezone.utc) - started).total_seconds()
        logger.info(
            f"Job monitor run {status} in {duration:.1f}s — "
            f"fetched={summary['fetched']} new={summary['new_jobs']} "
            f"scored={summary['scored']} failed={summary['failed']} "
            f"matched={summary['matched_jobs']}"
        )
        self.last_run = summary
        return summary

    async def _enrich_descriptions(self, client, companies, summary) -> set[int]:
        """Detail-fetch open jobs with placeholder descriptions (bounded).
        Live postings get real title/location/description; postings the
        source explicitly reports as gone get closed — this is the only
        closure path for incomplete (first-page-only) sources. Returns the
        ids whose detail page was requested this run."""
        capable = {}
        for company in companies:
            try:
                adapter = get_adapter(company["adapter"])
            except Exception:
                continue  # unknown adapter already recorded by the fetch loop
            if hasattr(adapter, "fetch_details"):
                capable[company["id"]] = adapter
        fetched: set[int] = set()
        if not capable:
            return fetched
        from core.jobs.models import Job
        budget = ENRICH_MAX_PER_RUN
        for job_dict in await self.store.jobs_needing_enrichment(
                ENRICH_MIN_DESCRIPTION_CHARS, 100):
            if budget <= 0:
                break
            adapter = capable.get(job_dict["company_id"])
            if adapter is None:
                continue
            budget -= 1
            fetched.add(job_dict["id"])
            try:
                job = Job(**{k: v for k, v in job_dict.items() if k in Job.__annotations__})
                details = await adapter.fetch_details(job, client)
                if not details:
                    continue
                if details.get("closed"):
                    closed = await self.store.record_detail_miss(job_dict["id"])
                    if closed:
                        summary["closed"] = summary.get("closed", 0) + 1
                        logger.info(
                            f"Closed job #{job_dict['id']} ({job_dict['title'][:60]}) — "
                            "source reports the posting no longer exists"
                        )
                    else:
                        logger.info(
                            f"Missed detail for job #{job_dict['id']} ({job_dict['title'][:60]}) — "
                            "source reports the posting no longer exists (miss 1/2)"
                        )
                else:
                    await self.store.update_job_details(job_dict["id"], details)
                    if details.get("title") or details.get("location"):
                        # Same proof of life the liveness check requires.
                        await self.store.mark_job_alive(job_dict["id"])
            except Exception as exc:
                message = f"Enrichment failed for job #{job_dict['id']}: {exc}"
                summary["warnings"].append(message)
                logger.warning(message)
        return fetched

    async def _check_unlisted_jobs(self, client, companies, summary, seen_before: str,
                                   skip_job_ids=frozenset(),
                                   skip_company_ids=frozenset()) -> None:
        """Re-check open jobs that an incomplete source stopped listing.
        Explicit "posting removed" pages count a miss (closed on the second);
        live pages refresh last_seen_at; anything ambiguous changes nothing."""
        from core.jobs.models import Job
        adapters = {}
        for company in companies:
            if company["id"] in skip_company_ids:
                continue  # its listing failed this run
            try:
                adapter = get_adapter(company["adapter"])
            except Exception:
                continue
            if getattr(adapter, "needs_liveness_checks", False) and hasattr(adapter, "fetch_details"):
                adapters[company["id"]] = adapter
        if not adapters:
            return
        jobs = await self.store.jobs_needing_liveness_check(
            list(adapters), seen_before, LIVENESS_MAX_PER_RUN)
        for job_dict in jobs:
            if job_dict["id"] in skip_job_ids:
                continue
            adapter = adapters[job_dict["company_id"]]
            try:
                job = Job(**{k: v for k, v in job_dict.items() if k in Job.__annotations__})
                details = await adapter.fetch_details(job, client)
                if not details:
                    continue
                if details.get("closed"):
                    if await self.store.record_detail_miss(job_dict["id"]):
                        summary["closed"] = summary.get("closed", 0) + 1
                        logger.info(f"Closed job #{job_dict['id']} ({job_dict['title'][:60]}) — "
                                    "unlisted and the source reports it no longer exists")
                elif details.get("title") or details.get("location"):
                    # Only a structured record matching this requisition proves
                    # it is live; the text-only fallback is ambiguous.
                    await self.store.mark_job_alive(job_dict["id"])
            except Exception as exc:
                message = f"Liveness check failed for job #{job_dict['id']}: {exc}"
                summary["warnings"].append(message)
                logger.warning(message)

    async def _send_health_alert(self, run_id: int, status: str, summary: dict) -> None:
        """DM the owner on health transitions only (never repeat while failing).
        Skipped/running rows carry no health signal; with no prior run the
        baseline is 'success' so a first-ever failure still alerts."""
        prev_status = "success"
        for run in await self.store.get_recent_runs(50):
            if run["id"] == run_id or run["status"] in ("skipped", "running"):
                continue
            prev_status = run["status"]
            break
            
        unix = int(time.time())
        if status in ("partial", "failed") and prev_status == "success":
            errors_text = "\n".join(summary["errors"])[:500] or "(no error detail)"
            quoted_errors = "\n".join(f"> {line}" for line in errors_text.split("\n"))
            msg = f"## ⚠️ Job monitor — {status} run\n{quoted_errors}\n-# <t:{unix}:f>"
            if not await self._notifier.notify(msg):
                logger.warning("Failed to deliver job-monitor failure alert")
            if self._context_note:
                first_err = (summary["errors"][0] if summary["errors"] else "unknown error")
                if len(first_err) > 100: first_err = first_err[:99] + "…"
                await self._context_note(f"[job monitor] run {status}: {first_err}")
        elif status == "success" and prev_status in ("partial", "failed"):
            msg = f"## ✅ Job monitor recovered\n-# latest run succeeded"
            if not await self._notifier.notify(msg):
                logger.warning("Failed to deliver job-monitor recovery alert")
            if self._context_note:
                await self._context_note(f"[job monitor] run {status}: recovered")
