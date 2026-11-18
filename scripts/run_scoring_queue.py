#!/usr/bin/env python3
"""Advance the job-scoring queue without a full monitor run.

Runs the same hybrid scorer path the running Helix service uses
(gemma local screen first, escalate >= threshold to Claude), but skips the
network fetch and the Discord digest, so it only advances the scoring queue.

Usage:
  .venv/bin/python scripts/run_scoring_queue.py --count-only
  .venv/bin/python scripts/run_scoring_queue.py --limit 25
"""
import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.config import load_config
from core.jobs import matcher
from core.jobs.store import JobStore


def parse_args():
    p = argparse.ArgumentParser()
    p.add_argument("--limit", type=int, default=25,
                   help="How many pending items to score (default 25).")
    p.add_argument("--count-only", action="store_true",
                   help="Only report how many items are pending and preview the top N.")
    p.add_argument("--db", type=Path, default=Path.home() / ".helix/jobs.db")
    return p.parse_args()


async def main_async(args):
    store = JobStore(args.db)
    await store.open()
    try:
        cfg = load_config(force_reload=True)
        jobs = cfg.jobs
        resume_text, prefs_text, combined_hash, warning = await asyncio.to_thread(
            matcher.load_scorer_inputs, jobs.resume_path, jobs.preferences_path
        )
        if warning:
            print(f"[warn] {warning}")
        if resume_text is None:
            print("[error] Resume not found; aborting.")
            return 1
        local_prompt, local_prompt_version = matcher.load_gemma_hybrid_prompt()
        threshold = jobs.hybrid_escalation_threshold
        us_only = getattr(jobs, "us_only", False)
        local_provenance = f"ollama:{jobs.hybrid_local_model}"
        print(f"resume_hash={combined_hash}  local={local_provenance}  "
              f"local_prompt={local_prompt_version}  threshold={threshold}  us_only={us_only}")

        pending = await store.hybrid_pending_jobs(
            10_000, local_provenance, local_prompt_version,
            combined_hash, threshold, us_only=us_only,
        )
        print(f"pending items in queue: {len(pending)}")

        if args.count_only:
            print(f"\n-- next {min(args.limit, len(pending))} to be scored "
                  "(newest first) --")
            for job in pending[: args.limit]:
                ls = job.get("local_score")
                escalate = "ESC->claude" if (isinstance(ls, int) and ls >= threshold) else "local-only"
                ls_txt = f"local={ls}" if isinstance(ls, int) else "local=none"
                print(f"  #{job['id']:<5} {ls_txt:<10} {escalate:<11} "
                      f"{str(job.get('location')):<22} {job.get('title','')[:60]}")
            return 0

        # Score exactly `limit` items: cap the pull at limit so only the next N
        # pending items are processed, mirroring the service's max_scored_per_run.
        jobs.max_scored_per_run = args.limit
        resolved_model = (cfg.models.resolve(jobs.scorer_model)
                          if jobs.scorer_backend == "claude" else jobs.scorer_model)
        result = await matcher.score_pending_hybrid(
            store, jobs, resume_text, prefs_text, combined_hash, resolved_model
        )
        print(f"\n-- scored {result['scored']} authoritative (claude) / "
              f"{result['failed']} failed --")
        print(f"local: scored={result['local_scored']} rejected={result['local_rejected']} "
              f"cached={result['local_cached']} failed={result['local_failed']} "
              f"escalated={result['escalated']}")
        for warn in result.get("warnings", []):
            print(f"[warn] {warn}")
        for err in result.get("errors", []):
            print(f"[error] {err}")
        if result["scored"] or result["failed"]:
            ids = tuple(job["id"] for job in pending[: args.limit])
            if ids:
                cur = await store._db.execute(
                     "SELECT j.id, c.name AS company_name, j.title, "
                     "l.score AS local, s.score AS claude, "
                     "s.model, s.attempts FROM jobs j "
                     "LEFT JOIN companies c ON c.id=j.company_id "
                     "LEFT JOIN local_scores l ON l.job_id=j.id "
                     "LEFT JOIN scores s ON s.job_id=j.id "
                     f"WHERE j.id IN ({','.join('?'*len(ids))}) ORDER BY j.first_seen_at DESC",
                     ids,
                 )
                rows = [dict(r) for r in await cur.fetchall()]
                print("\n-- results for this run's items --")
                for r in rows:
                    ls = r.get("local"); cs = r.get("claude")
                    print(f"   #{r['id']:<5} local={str(ls):<5} claude={str(cs):<5} "
                          f"{str(r.get('company_name'))[:16]:<16} {str(r.get('title'))[:52]}")
            return 0
    finally:
        await store.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main_async(parse_args())))
