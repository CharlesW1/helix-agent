"""Run the job monitor fetch, score, and notification pipeline."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

import httpx

from core.jobs import digest, matcher
from core.jobs.adapters import get_adapter

logger = logging.getLogger("helix.jobs")

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()

class JobMonitorService:
    """Coordinates a complete monitor run without overlapping executions."""

    def __init__(self, store, cfg_getter, notifier):
        self.store = store
        self._cfg_getter = cfg_getter
        self._notifier = notifier
        self._lock = asyncio.Lock()
        self.last_run: dict | None = None
        self._task: asyncio.Task | None = None

    @property
    def running(self) -> bool:
        return self._lock.locked() or (self._task is not None and not self._task.done())

    def start(self, source: str = "scheduled") -> bool:
        if self.running:
            if source == "scheduled":
                asyncio.create_task(self.store.record_skipped_run(source))
            return False

        self._task = asyncio.create_task(self._run_internal(source))
        self._task.add_done_callback(self._on_done)
        return True

    async def run(self, source: str = "scheduled") -> dict | None:
        # Compatibility for scheduler and older callers
        if not self.start(source):
            raise RuntimeError("run already in progress")
        return await self._task

    def _on_done(self, task):
        try:
            task.result()
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.exception("Unexpected exception in job monitor run")

    async def _run_internal(self, source: str) -> dict:
        async with self._lock:
            cfg = self._cfg_getter()
            jobs_cfg = cfg.jobs
            summary = {
            "started_at": _now(), "fetched": 0, "new_jobs": 0,
            "scored": 0, "failed": 0, "matched_jobs": 0, "errors": [], "warnings": [],
        }

        logger.info(f"Starting job monitor run (source: {source})")
        run_id = await self.store.create_run(source)
        start_time = datetime.now()

        async with httpx.AsyncClient() as client:
            # 1. Fetch
            enabled_companies = [c for c in await self.store.list_companies() if c["enabled"]]
            for company in enabled_companies:
                try:
                    adapter = get_adapter(company["adapter"])
                    adapter_cfg = json.loads(company["adapter_config"])
                    result = await adapter.fetch(adapter_cfg, client)
                    for job in result.jobs:
                        job.company_id = company["id"]
                    await self.store.record_fetch(company["id"], ok=True, error=None)
                    summary["fetched"] += 1
                    summary["new_jobs"] += await self.store.sync_jobs(company["id"], result)
                    summary["warnings"].extend(
                        f"{company['name']}: {warning}" for warning in result.warnings
                    )
                except Exception as exc:
                    message = f"{company['name']}: {exc}"
                    await self.store.record_fetch(company["id"], ok=False, error=message)
                    summary["errors"].append(message)
                    logger.warning(message)

            # 2. Enrich descriptions
            enrich_fetches = 0
            for company in enabled_companies:
                if enrich_fetches >= 10:
                    break
                adapter = get_adapter(company["adapter"])
                if not hasattr(adapter, "fetch_description"):
                    continue
                unscored = await self.store.unscored_jobs(100)
                for job_dict in unscored:
                    if enrich_fetches >= 10:
                        break
                    if job_dict["company_id"] != company["id"]:
                        continue
                    desc = job_dict["description"] or ""
                    if not desc or desc.startswith("(Google Careers listing:"):
                        try:
                            from core.jobs.models import Job
                            job_obj = Job(**{k: v for k, v in job_dict.items() if k in Job.__annotations__})
                            new_desc = await adapter.fetch_description(job_obj, client)
                            if new_desc:
                                await self.store._db.execute("UPDATE jobs SET description=? WHERE id=?", (new_desc, job_dict["id"]))
                                await self.store._db.commit()
                        except Exception as exc:
                            warn_msg = f"Enrichment failed for job {job_dict['id']}: {exc}"
                            summary["warnings"].append(warn_msg)
                            logger.warning(warn_msg)
                        finally:
                            enrich_fetches += 1

        # 3. Score
        try:
            resume_path = Path(jobs_cfg.resume_path).expanduser()
            resume_text = await asyncio.to_thread(resume_path.read_text)
        except OSError as exc:
            err = f"Resume unavailable: {exc}"
            summary["errors"].append(err)
            logger.warning(err)
        else:
            try:
                resolved_model = cfg.models.resolve(jobs_cfg.scorer_model) if jobs_cfg.scorer_backend == "claude" else jobs_cfg.scorer_model
                score_result = await matcher.score_pending(self.store, jobs_cfg, resume_text, resolved_model)
                summary["scored"] = score_result["scored"]
                summary["failed"] = score_result["failed"]
            except Exception as exc:
                err = f"Scoring failed: {exc}"
                summary["errors"].append(err)
                logger.warning(err)

        # 4. Digest
        try:
            sent_result = await digest.send_digest(
                self.store, self._notifier, jobs_cfg.score_threshold
            )
            summary["matched_jobs"] = sent_result["jobs_sent"]
        except Exception as exc:
            err = f"Digest failed: {exc}"
            summary["errors"].append(err)
            logger.warning(err)

        # Determine status
        status = "success"
        if summary["errors"]:
            status = "partial"
            fetch_err_count = len([e for e in summary["errors"] if any(c["name"] in e for c in enabled_companies)])
            if enabled_companies and fetch_err_count >= len(enabled_companies):
                status = "failed"

        await self.store.update_run(run_id, status, summary)

        # 5. Alerting
        try:
            recent = await self.store.get_recent_runs(2)
            if len(recent) == 2:
                prev = recent[1]
                if status in ("partial", "failed") and prev["status"] == "success":
                    errors_text = "\n".join(summary["errors"])[:500]
                    msg = f"Job monitor run {status} with errors:\n{errors_text}"
                    ok = await self._notifier.notify(msg, "admin")
                    if not ok:
                        logger.warning("Failed to send failure alert DM")
                elif status == "success" and prev["status"] in ("partial", "failed"):
                    ok = await self._notifier.notify("Job monitor run recovered and is now successful.", "admin")
                    if not ok:
                        logger.warning("Failed to send recovery alert DM")
        except Exception as exc:
            logger.warning(f"Failed to check/send failure alert: {exc}")

        duration = (datetime.now() - start_time).total_seconds()
        logger.info(f"Run complete in {duration:.1f}s. fetched={summary['fetched']}, new={summary['new_jobs']}, scored={summary['scored']}, failed={summary['failed']}, sent={summary['matched_jobs']}")

        self.last_run = summary
        return summary
