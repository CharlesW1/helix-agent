# Jobs Cron Experience Improvements — Design

**Status: APPROVED — scope confirmed by user 2026-07-15; Codex-reviewed (gpt-5.6-sol, read-only) same day.**

## Context

The job monitor (spec: `2026-07-09-job-monitor-design.md`) is merged and running
in production (`~/.helix`, cron `0 3 * * *`, scorer `claude:claude-sonnet-4-6`).
The pipeline works, but the **feedback loop around the scheduled run is broken
or missing**: run outcomes are invisible in the UI (field-name mismatches),
in-memory only (lost on restart), unlogged, and a silently failing pipeline is
indistinguishable from "no matches". The host is a MacBook that sleeps, so the
3am run can silently skip a day (misfire grace is 1h; heartbeat misfire
warnings already appear in the log). Additionally, Google jobs are scored on
title alone (placeholder description) — production shows max Google score 68
against a threshold of 70, so no Google job has ever reached the digest.

This spec covers two waves of fixes plus one scoring-quality improvement.
All items were verified against the code by Claude and independently by Codex.

## Wave 1 — Bug fixes

1. **UI/API field mismatches** (`web/static/index.html`):
   - `:1785` reads `jobsStatus.last_run_summary`; API sends `last_run` →
     Run-now result card never displays.
   - `:1087` reads `last_run.time`; summary has `started_at` → "Last:" line
     never renders.
   - `:1130` reads `jobsRunResult.new`; summary key is `new_jobs`.
   Fix the UI to match the API contract (which Wave 2 item 7 extends).
2. **Settings form blanks after save** (`index.html:1870`): the PUT response
   `{next_run}` replaces the whole `jobsSettings` object. Merge `next_run`
   into the existing object instead (or reload settings after save).
3. **Settings PUT validation** (`web/app.py:630`): validate a merged payload
   with explicit types/ranges — `score_threshold` int 0–100,
   `max_scored_per_run` int 1–500, `scorer_model` non-empty string,
   `enabled` bool, `resume_path` non-empty string. 422 on violation.
   Add `.number` modifier to the Alpine numeric inputs (`index.html:~1262`).
4. **Manual run robustness** (`web/app.py:697`, `core/jobs/service.py:35`):
   - Make start atomic: replace the `running` check + `create_task` with a
     `JobMonitorService.start(source)` method that atomically claims the run
     (returns False/raises if busy) before spawning, eliminating the
     check/start race (two clicks → one unobserved crash).
   - Retain the task reference on the service; attach a done-callback that
     logs unexpected exceptions.
   - A scheduled firing while a manual run is active must record a `skipped`
     run (Wave 2 item 7), not raise an unhandled `RuntimeError`.
5. **Logging** (`core/jobs/service.py`): module logger `helix.jobs`. Log run
   start (with source), completion with a one-line summary (duration,
   fetched, new, scored, failed, sent), and each collected error/warning at
   WARNING. A nightly run must leave a trace in `helix.log`.
6. **Poll + summary semantics** (`index.html:1778`): the Run-now poll stops
   after ~3min and shows a stale summary even if the run is still active —
   keep polling while `running` (with a hard cap that then says "still
   running, check status later" instead of showing the previous summary).
   In the summary, `sent` counts Discord message chunks — add
   `matched_jobs` (count of jobs actually notified) and display that.

## Wave 2 — Cron experience features

7. **Persisted run history.** Migration v2 adds:
   ```sql
   CREATE TABLE runs (
     id INTEGER PRIMARY KEY,
     source TEXT NOT NULL,             -- 'scheduled' | 'manual' | 'catchup'
     status TEXT NOT NULL,             -- 'running' | 'success' | 'partial' | 'failed' | 'skipped'
     started_at TEXT NOT NULL,
     finished_at TEXT,
     summary_json TEXT NOT NULL DEFAULT '{}'
   );
   ```
   `service.run(source)` inserts a `running` row on start and updates it on
   completion: `failed` if the run raised or every enabled company's fetch
   errored, `partial` if `errors` is non-empty (incl. digest delivery
   failure), else `success`. A crash mid-run leaves a `running` row; rows
   older than 24h still `running` are treated as `failed` when read.
   `/api/jobs/status` reads `last_run` (durable) and `recent_runs` (last 10)
   from the table. UI: durable "Last run" line with status badge + a compact
   collapsible last-10 list (time, source, status, one-line summary).
   Prune: keep the newest 200 rows.
8. **Failure alerting.** After each run, compare with the previous persisted
   run: on transition success→(partial|failed), send one owner DM via
   `NotificationService.notify()` summarizing the errors (≤ ~500 chars);
   on transition back to success, send a one-line recovery note. No repeat
   DMs while a failure persists. Digest delivery failure and scorer
   preflight/parse failures count toward unhealthy status, not just fetch
   errors. If the failure DM itself fails to send, log at WARNING (the run
   row already persists the state).
9. **Sleep/downtime catch-up.**
   - Widen the scheduler registration (`main.py:239`) to
     `misfire_grace_time=20*3600` with `coalesce=True` so a wake-from-sleep
     later in the day still fires the missed 3am run naturally.
   - On startup (after scheduler start): if `cfg.jobs.enabled`, no
     `success|partial` run within 25h, AND no run attempt of any status
     within 2h (restart-loop guard), start a one-shot `catchup` run through
     the same atomic `start()` path.
10. **Rescore stale scores.** A score is *stale* when `resume_hash` differs
    from the current resume's hash or `prompt_version` differs from
    `matcher.PROMPT_VERSION`. `/api/jobs/status` includes `stale_scores`
    count. `POST /api/jobs/rescore` resets stale scores (score=NULL,
    attempts=0, last_error=NULL — the row re-enters the existing
    `unscored_jobs` pipeline under `max_scored_per_run`) and, if idle,
    kicks a manual run. UI: "Rescore stale (N)" button in Settings, hidden
    when N=0. Already-notified jobs keep `notified_at` (no re-ping);
    newly-above-threshold unnotified jobs flow into the next digest
    naturally.
11. **Job ids in the digest** (`core/jobs/digest.py:_job_block`): prefix each
    block with `#<job_id>` so the user can reply "dismiss #123" / "more
    about #123" and the agent can act via the DB/API. Update the workspace
    `TOOLS.md` note to mention the id convention.

## Scoring quality (item 12)

12. **Google job descriptions.** The Google adapter emits placeholder
    descriptions, so the scorer sees titles only. Add an optional adapter
    capability `async fetch_description(job, client) -> str | None`
    (implemented by `GoogleCareersAdapter` fetching the job detail page
    `…/jobs/results/<id>-<slug>` — same allowed host, not disallowed by
    robots.txt which only blocks `?page=`; parse the description text from
    the server-rendered HTML, strip to plain text). After sync and before
    scoring, the service enriches **new jobs whose description is empty or
    placeholder** for companies whose adapter has the capability, bounded
    at **10 detail fetches per run** (config not needed; constant is fine).
    Failures are per-job warnings; the job keeps its placeholder and is
    scored anyway. Capture one real detail-page fixture at
    `tests/fixtures/jobs/google_detail.html` (trimmed).

## Constraints

- `SAFE_BACKENDS` and the no-tools scoring boundary are untouched.
- Migrations are additive, gated on `PRAGMA user_version` (existing pattern).
- UI stays in the existing Alpine.js patterns; all new fields render via
  text bindings only (never raw HTML).
- Tests follow `tests/test_jobs.py` conventions: mocked adapters/scorer/
  notifier, no live network or LLM. Baseline 111 tests must stay green.

## Testing

- Runs table: status derivation (success/partial/failed/skipped), crash
  leaves `running` → read as failed after 24h, prune at 200.
- Alerting: DM exactly once on success→failure transition, recovery note,
  no repeats while failing; digest-delivery failure marks run partial.
- Catch-up: fires when last success >25h; suppressed by the 2h
  restart-loop guard and when a run is already active.
- Rescore: stale detection on both hash and prompt version; reset rows
  re-enter `unscored_jobs`; `notified_at` preserved.
- Atomic start: concurrent `start()` calls → exactly one run; scheduled
  overlap records `skipped`.
- Settings PUT: range/type violations → 422; valid payload persists and
  reschedules.
- Digest: `#id` present; `matched_jobs` counts jobs, not chunks.
- Google enrichment: fixture-based; cap respected; failure → warning +
  placeholder retained.
- UI contract: status payload includes durable `last_run`, `recent_runs`,
  `stale_scores` (API-level assertions; no browser tests).

## Codex review disposition (2026-07-15)

All six claimed bugs confirmed. Proposal adjustments folded in: runs table
gained `source`/`status` enums and skipped-run recording; alerting counts
scorer + delivery failures and fires on transitions only; catch-up gained
the widened misfire grace and min-retry-interval guard; rescore must
actually reset rows into the pending pipeline (not just detect); digest ids
kept narrow (no claim of full conversational tooling). Codex's five
material misses (manual-run race, scheduled-overlap raise, poll timeout
lying, `sent` semantics, settings-blank bug) are incorporated as items 4,
6, and 2. Weekly "still alive" DM deferred.
