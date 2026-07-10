"""Run the job monitor fetch, score, and notification pipeline."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

import httpx

from core.jobs import digest, matcher
from core.jobs.adapters import get_adapter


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

    @property
    def running(self) -> bool:
        return self._lock.locked()

    async def run(self) -> dict:
        if self._lock.locked():
            raise RuntimeError("run already in progress")

        async with self._lock:
            cfg = self._cfg_getter()
            jobs_cfg = cfg.jobs
            summary = {
                "started_at": _now(), "fetched": 0, "new_jobs": 0,
                "scored": 0, "failed": 0, "sent": 0, "errors": [], "warnings": [],
            }

            async with httpx.AsyncClient() as client:
                for company in await self.store.list_companies():
                    if not company["enabled"]:
                        continue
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

            try:
                resume_path = Path(jobs_cfg.resume_path).expanduser()
                resume_text = await asyncio.to_thread(resume_path.read_text)
            except OSError as exc:
                summary["errors"].append(f"Resume unavailable: {exc}")
            else:
                try:
                    resolved_model = cfg.models.resolve(jobs_cfg.scorer_model) if jobs_cfg.scorer_backend == "claude" else jobs_cfg.scorer_model
                    score_result = await matcher.score_pending(self.store, jobs_cfg, resume_text, resolved_model)
                    summary["scored"] = score_result["scored"]
                    summary["failed"] = score_result["failed"]
                except Exception as exc:
                    summary["errors"].append(f"Scoring failed: {exc}")

            try:
                sent_result = await digest.send_digest(
                    self.store, self._notifier, jobs_cfg.score_threshold
                )
                summary["sent"] = sent_result["sent"]
            except Exception as exc:
                summary["errors"].append(f"Digest failed: {exc}")

            self.last_run = summary
            return summary
