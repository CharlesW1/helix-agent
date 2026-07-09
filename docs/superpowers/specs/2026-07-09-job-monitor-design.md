# Job Monitor for Helix — Design

**Status: COMPLETE — Parts 1 and 2 designed, Codex-reviewed, and revised; pending final user approval.**

## Context

Helix is a personal AI agent harness wrapping the Claude Code CLI (`claude -p`).
It runs 24/7 with: an APScheduler instance on the main asyncio loop (heartbeat +
user crons), a FastAPI admin web UI (`web/app.py` + `web/static/index.html`),
Discord/Telegram bot adapters, and a `NotificationService`
(`core/notification_service.py`) that can DM the owner on Discord.

Goal: add a **job monitor** to this private fork. The user is currently
employed and wants to passively watch target companies' job boards and get
notified only about postings that match their resume well. Application
tracking, resume tailoring, and cover letters are deferred to later phases;
this design lays foundations without building them.

Decisions made during brainstorming:
- Fully inside the Helix fork (approach C), not a standalone tool.
- LLM scoring through a pluggable backend: one-shot CLI calls to `claude -p`
  (via Helix's cli_backend), `codex exec`, or `agy --print`. A single backend
  + model is selected in config (switchable anytime); the interface leaves
  room for tiered or ensemble strategies later without building them now.
- Digest delivered as a **direct DM from the existing Helix Discord bot**
  (via NotificationService) — NOT a channel webhook. The digest lands in the
  user's existing conversation with their agent, so they can reply
  ("tell me more about #2", "dismiss the Stripe one") and the agent can act
  by querying the jobs DB. No new credentials or webhook URLs.
- Digest + browsable web dashboard (Jobs tab in the admin UI).

## Part 1 — Backend

### Module layout (new package)

```
core/jobs/
  __init__.py
  models.py     # dataclasses: Company, Job, Score
  store.py      # aiosqlite access — ~/.helix/jobs.db, WAL, migrations
  adapters.py   # Greenhouse / Lever / Ashby fetchers (public JSON APIs)
  matcher.py    # ScorerBackend interface + claude/codex/agy implementations
  digest.py     # Formats + sends the Discord digest via NotificationService
  service.py    # Orchestrates one monitor run; entry point for scheduler & API
```

### Data model (SQLite, `~/.helix/jobs.db` — separate from sessions DB)

- **companies**: `id, name, ats ('greenhouse'|'lever'|'ashby'), slug, enabled,
  last_fetch_at, last_fetch_ok, last_fetch_error, consecutive_failures`
- **jobs**: `id, company_id, external_id, title, location, department, url,
  description, posted_at (nullable), first_seen_at, last_seen_at, misses,
  closed_at, user_state, notified_at, raw_json`
  - Dedup key: `UNIQUE(company_id, external_id)`.
  - `user_state` lifecycle: `new → interested | dismissed | applied`.
  - `notified_at` is separate from `user_state` so threshold/resume changes
    can re-surface jobs that were never brought to the user's attention.
  - A job is marked closed (`closed_at`) only after **two consecutive
    successful fetches** of its board fail to include it (`misses` counter) —
    a transient outage or empty response must never mass-close jobs.
- **scores**: `job_id (UNIQUE), score (0–100), rationale, missing_skills,
  model, prompt_version, resume_hash, attempts, last_error, scored_at` —
  one current score per job, upserted on rescore; `resume_hash` +
  `prompt_version` identify stale scores after resume/prompt changes
  (score history is a later-phase concern, not kept now)

Schema is created and evolved via numbered migrations gated on
`PRAGMA user_version`, so later phases (applications, contacts) are additive
migrations rather than rewrites.

Storage uses `aiosqlite` (same as `core/session_manager.py`), WAL mode,
`busy_timeout`, short transactions, and never holds a transaction open across
a network fetch or LLM call.

### Pipeline (one "run", in `service.py`)

Everything is async end-to-end — Helix runs uvicorn, the bots, and APScheduler
on one asyncio loop, so no blocking HTTP or subprocess calls.

1. **Fetch** — each enabled company is fetched independently
   (`httpx.AsyncClient`, per-request timeout); one company failing does not
   affect the others. Failures increment `consecutive_failures` and record
   `last_fetch_error`; recovery resets them. No retry machinery — runs are
   hours apart, the next run is the retry. Public unauthenticated endpoints:
   - `boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true`
   - `api.lever.co/v0/postings/{slug}?mode=json`
   - `api.ashbyhq.com/posting-api/job-board/{slug}`
   Each ATS gets its own normalizer with nullable fields (e.g. Greenhouse list
   responses may lack reliable `posted_at`); the raw payload is preserved in
   `raw_json`. Descriptions are **stripped to plain text at ingestion**
   (Greenhouse `content` is HTML — untrusted markup must never reach the UI
   or the LLM as renderable HTML; the original stays in `raw_json`). New rows
   get `user_state='new'`.
2. **Score** — unscored jobs (attempts < 3) go to the matcher in batches sized
   by a character budget, not a fixed count. Scoring goes through a
   **`ScorerBackend` interface** in `matcher.py` with three implementations,
   each an async one-shot subprocess with a timeout:
   - `claude` — `claude -p` through a new **text-only mode** in
     `core/cli_backend.py`: model resolved via `cfg.models.resolve()`,
     **all tools explicitly disallowed** (note: Bash must be blocked via
     `--disallowedTools`, not by omission from `--allowedTools`).
   - `codex` — `codex exec -s read-only --skip-git-repo-check -o <tmpfile>`;
     final answer read from the output file, not stdout.
   - `agy` — `agy --print --sandbox --model <model>`.
   The active backend + model come from config (`jobs.scorer_backend`,
   `jobs.scorer_model`) and are switchable without a restart. All backends
   run with tools disabled/sandboxed — job descriptions are untrusted web
   content (prompt-injection surface).
   Input: resume profile + job descriptions; output: strict JSON
   `[{job_id, score, rationale, missing_skills}]`. On parse failure the batch
   falls back to per-job scoring; persistent failures record `last_error` and
   increment `attempts` (capped at 3, surfaced in the UI). The `scores.model`
   column records `backend:model` so scores from different backends are
   distinguishable.
3. **Digest** — selection is `notified_at IS NULL AND score ≥ threshold AND
   user_state = 'new'`. Below-threshold jobs are left **unstamped** — so
   lowering the threshold later naturally includes them in the next digest
   (no requeue mechanism needed). A digest carries at most 10 jobs (newest
   first) with an "and N more in the dashboard" overflow line, formatted as
   one Discord DM (title, company, location, score, one-line rationale,
   link), chunked to Discord's 2000-char message limit.
   `NotificationService.notify()` is extended to report delivery success;
   `notified_at` is set **only after confirmed send**. No matches → no
   message.

### Scheduling & config

- A **native APScheduler job** registered in `main.py` next to the heartbeat —
  not an agent-prompt cron, so scheduled checks cost zero tokens. Guards:
  `max_instances=1`, `coalesce=True`, sensible `misfire_grace_time`, plus a
  service-level `asyncio.Lock` shared with the web API's manual "run now"
  route so scheduled and manual runs cannot overlap.
- New `JobsConfig` in `HelixConfig` (`core/config.py`, existing Pydantic
  pattern): `enabled (default false), schedule ("0 9,17 * * *"),
  score_threshold (70), scorer_backend ("claude"), scorer_model ("haiku"),
  resume_path (default "~/.helix/workspace/jobs/resume.md")`.
- **Resume profile** at `~/.helix/workspace/jobs/resume.md` — plain markdown
  the user (or their agent, conversationally) edits. Its hash is stored with
  each score (`resume_hash`) so stale scores are identifiable after resume
  edits. Watchlist companies live in the DB, managed from the web UI — no
  restart to add a company.

## Part 2 — Web UI/API, error surfacing, testing

### API routes (in `web/app.py`, all behind existing `require_auth`)

Static routes are registered **before** parameterized ones (FastAPI matches in
registration order — the repo already does this for `/api/queue/done` vs
`/api/queue/{task_id}`), and job-id routes use the `{job_id:int}` converter.

- `GET /api/jobs` — list with filters (`company`, `min_score`, `user_state`,
  `include_closed`), sorted by score or first-seen, paginated
- `GET /api/jobs/status` — last/next run time (`next_run` read from the live
  APScheduler job), per-company fetch health, count of unscored jobs, last
  matcher error
- `GET/PUT /api/jobs/settings` — threshold, schedule, scorer backend/model,
  enabled. The PUT validates the cron expression
  (`CronTrigger.from_crontab`), saves config, then immediately
  reschedules/adds/removes the fixed-id APScheduler job (same live-mutation
  pattern as the existing `/api/crons` routes) and returns the updated
  `next_run`. Threshold changes need no requeue mechanism — digest selection
  re-evaluates unstamped jobs every run (see Part 1).
- `GET/POST /api/jobs/companies`, `PATCH/DELETE
  /api/jobs/companies/{company_id}` — watchlist CRUD. Adding a company
  performs a **live test-fetch** of the slug (`httpx.AsyncClient`, short
  timeout, no DB write unless validation succeeds) so a typo'd board name
  fails immediately instead of silently fetching nothing.
- `POST /api/jobs/run` — manual run; shares the service `asyncio.Lock`,
  returns `409` if a run is already in progress
- `GET /api/jobs/{job_id:int}` — full detail: description, score, rationale,
  missing skills
- `PATCH /api/jobs/{job_id:int}/state` — set `interested | dismissed |
  applied` (or back to `new`)

### Jobs tab (in `web/static/index.html`, existing tab + theme patterns)

Three panels:
1. **Jobs list** — score badge, title (links to posting), company, location,
   first-seen date, one-click state buttons (interested / dismiss / applied).
   Filters: min-score, state, company. Row click expands rationale, missing
   skills, description.
2. **Companies** — add form (name, ATS dropdown, slug) with inline validation
   from the test-fetch; per-company health dot (last fetch OK/error message +
   consecutive-failure count), enable/disable toggle.
3. **Settings** — threshold slider, cron schedule, scorer backend/model
   dropdowns, enabled toggle, and a **Run now** button showing the result
   summary ("fetched 4 boards, 3 new jobs, 1 match").

The Jobs tab gets a dedicated state block with **per-panel loading and error
fields**; every API call surfaces failures in the panel it belongs to (the
existing dashboard has silent `catch {}` calls — the Jobs tab must not add
more). Descriptions, rationales, and missing skills render via **text
bindings only, never raw HTML** (defense in depth on top of plain-text
ingestion).

### Error surfacing

Everything captured in Part 1's schema becomes visible: company health dots,
jobs with exhausted scoring attempts get a warning badge with `last_error`,
and the status bar shows last run / next scheduled run / digest delivery
failures. Nothing fails silently into logs alone.

### Testing (pytest, existing `tests/` conventions; no live network or LLM)

- **Adapters**: recorded real JSON fixtures per ATS → assert normalized
  output; malformed/empty payload cases
- **Store**: dedup upsert, two-consecutive-miss close rule, `user_state`
  transitions, `notified_at` rules, migration from empty DB
- **Matcher**: prompt assembly, strict-JSON parsing with per-job fallback,
  attempts cap, backend command construction (subprocess mocked)
- **Digest**: threshold filtering, 2000-char chunking, `notified_at` set only
  on confirmed send (mocked delivery failure)
- **Service**: full-run orchestration with mocked adapters/scorer; lock
  prevents overlapping runs
- **API (FastAPI TestClient + fake scheduler)**: auth required on all routes,
  static-vs-parameterized route ordering, settings PUT reschedules/removes
  the scheduler job and returns `next_run`, failed company test-fetch
  persists nothing, `run` returns 409 while locked
- **Threshold contract**: lowering the threshold surfaces previously
  below-threshold unstamped jobs in the next digest, capped at 10 with
  overflow count

### Agent integration

A note in the workspace `TOOLS.md` documents the jobs DB path and API so the
agent can answer conversational queries ("any new matches this week?") from
day one.

## Later phases (foundations only)

- Phase 2: job detail view, resume tailoring, cover letter drafts (reuses
  matcher pipeline and stored descriptions).
- Phase 3: application tracker (`user_state='applied'` exists; full tracker
  arrives as an additive migration), contacts, funnel analytics.

## Codex review disposition (2026-07-09)

**Part 1** — 14 findings; all accepted and folded in except:
- Adding `applications`/`contacts`/`application_events`/`generated_artifacts`
  tables now — rejected (YAGNI); migrations-from-day-one is the foundation.
- Exponential backoff for fetches — trimmed; failure counter + next scheduled
  run is sufficient at this cadence.

**Part 2** — 7 findings; all accepted and folded in. Notable: the
threshold-change finding exposed a Part 1 flaw (below-threshold jobs stamped
`notified_at` could never resurface); fixed by leaving them unstamped and
capping digests at 10 jobs. XSS via Greenhouse HTML descriptions fixed at
ingestion (plain-text strip) plus text-only rendering.
