# Job Monitor for Helix — Design

**Status: COMPLETE — Parts 1 and 2 designed, Codex-reviewed, and revised; pending final user approval.**

## Context

Helix is a personal AI agent harness wrapping the Claude Code CLI (`claude -p`).
It runs 24/7 with: an APScheduler instance on the main asyncio loop (heartbeat +
user crons), a FastAPI admin web UI (`web/app.py` + `web/static/index.html`),
Discord/Telegram bot adapters, and a `NotificationService`
(`core/notification_service.py`) that can DM the owner on Discord.

Goal: add a **job monitor** to this private fork. The user is currently
employed and wants to passively watch **specific target companies** (initially
Google and Discord, more TBD) and get notified only about postings that match
their resume well. Each company's **own career site is the source of truth** —
not general job boards, which merely mirror it. Some targets' official boards
are hosted on a standard ATS (Discord's careers page is Greenhouse-backed, so
the Greenhouse API *is* its source of truth); others (Google Careers) need a
company-specific adapter. Growing the watchlist must be a **repeatable,
agent-executable onboarding procedure** (see runbook section). Application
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
  store.py     # aiosqlite access — ~/.helix/jobs.db, WAL, migrations
  adapters/
    __init__.py # adapter registry: name → BoardAdapter
    base.py     # BoardAdapter: async fetch(config) -> FetchResult
    greenhouse.py, lever.py, ashby.py   # standard ATS adapters
    custom/     # one module per company-specific site, e.g. google.py
  matcher.py    # ScorerBackend interface + claude/codex/agy implementations
  digest.py     # Formats + sends the Discord digest via NotificationService
  service.py    # Orchestrates one monitor run; entry point for scheduler & API
docs/superpowers/runbooks/
  onboard-company.md  # repeatable agent instructions for adding a company
```

### Data model (SQLite, `~/.helix/jobs.db` — separate from sessions DB)

- **companies**: `id, name, adapter (registry name: 'greenhouse'|'lever'|
  'ashby'|'google'|...), adapter_config (JSON: slug/URL/filter params),
  enabled, last_fetch_at, last_fetch_ok, last_fetch_error,
  consecutive_failures`
- **jobs**: `id, company_id, external_id, title, location, department, url,
  description, posted_at (nullable), first_seen_at, last_seen_at, misses,
  closed_at, user_state, notified_at, raw_json`
  - Dedup key: `UNIQUE(company_id, external_id)`. **Dedup contract:** one
    normalized job per source requisition; `external_id` derives only from
    the source's immutable requisition/job id (never from URL slugs or
    titles, which change); a requisition posted in several locations is one
    job with aggregated locations. Adapter tests must assert id stability
    across re-fetches.
  - `user_state` lifecycle: `new → interested | dismissed | applied`.
  - `notified_at` is separate from `user_state` so threshold/resume changes
    can re-surface jobs that were never brought to the user's attention.
  - Adapters return `FetchResult(jobs, complete, warnings)` — `complete`
    means the adapter saw the whole board. If an adapter skips malformed
    entries, it must return `complete=False`. A job is marked closed
    (`closed_at`) only after **two consecutive successful and complete
    fetches** fail to include it (`misses` counter) — a transient outage,
    empty response, or partial crawl must never mass-close jobs. A genuinely
    empty ATS board returns `complete=False` and never auto-closes jobs. Jobs
    from inherently incomplete sources are not closed by the main sync;
    Google instead detail-checks jobs still under the enrichment threshold,
    increments `misses` when the detail response reports closure, and closes
    only on the second strike. Jobs above the enrichment threshold are not yet
    covered by Google liveness checks (follow-up work).
  - If a previously closed job reappears, its `closed_at` is cleared and its
    score row is deleted so the normal pipeline rescores it. `notified_at` and
    `user_state` persist.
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

1. **Fetch** — each enabled company is fetched independently through its
   registered adapter (`httpx.AsyncClient`, per-request timeout); one company
   failing does not affect the others. Failures increment
   `consecutive_failures` and record `last_fetch_error`; recovery resets
   them. No retry machinery — runs are daily, the next run is the retry.
   Built-in ATS adapters use public unauthenticated endpoints:
   - `boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true`
   - `api.lever.co/v0/postings/{slug}?mode=json`
   - `api.ashbyhq.com/posting-api/job-board/{slug}`
   Company-specific adapters (starting with **Google Careers**) live in
   `adapters/custom/`, implement the same `BoardAdapter` interface, and are
   produced by following the onboarding runbook. Initial watchlist: Discord
   (greenhouse adapter, slug `discord`) and Google (custom adapter).
   **Google adapter policy (verified 2026-07-09):** Google Careers has no
   public JSON API; the search results page is server-rendered, fetchable
   unauthenticated, and carries stable numeric requisition ids. Google's
   robots.txt disallows **paginated** results (`?page=`) but not the first
   page, so the adapter fetches only the **first page of a small set of
   filtered queries** from `adapter_config` (e.g. q="software engineer" +
   location), no pagination, and returns `complete=False` — bounding volume
   (an unfiltered crawl would be ~3,500 postings) and staying within
   robots.txt. New postings surface on page 1 of a dated/filtered query;
   main-sync closure tracking is disabled for this source; the bounded detail
   checks described above provide two-strike closure detection. Every
   adapter normalizes to the same `Job` shape with nullable fields (e.g.
   Greenhouse list responses may lack reliable `posted_at`); the raw payload
   is preserved in `raw_json`. Descriptions are **stripped to plain text at
   ingestion** (ATS content is HTML — untrusted markup must never reach the
   UI or the LLM as renderable HTML; the original stays in `raw_json`). New
   rows get `user_state='new'`.
2. **Score** — unscored jobs (attempts < 3) go to the matcher in batches sized
   by a character budget, not a fixed count, with a **per-run cap**
   (`jobs.max_scored_per_run`, default 30, newest first) so a first run
   against a large board can't turn into hundreds of Opus calls; the
   remainder carries over to subsequent runs. Scoring goes through a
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
   `jobs.scorer_model`) and are switchable without a restart. Job
   descriptions are untrusted web content (prompt-injection surface), so a
   **no-tools/no-network execution boundary is a hard requirement** for the
   scoring call. The `claude` backend enforces this verifiably
   (`--disallowedTools`); `agy --sandbox` permits tool execution inside
   isolation, which is **not** equivalent — during implementation the agy
   backend must be tested for an enforceable no-tools mode, and if none
   exists, scoring falls back to the `claude` backend with the failure
   surfaced in `/api/jobs/status` (the agy default remains the user's intent,
   contingent on this check). Scoring also **preflights the model**: the
   requested id must appear in `agy models` output and be pinned exactly —
   agy silently falls back to its default model on unrecognized `--model`
   ids (verified on this machine), so an unconfirmable model fails the run
   loudly rather than scoring with the wrong model.
   Input: resume profile + job descriptions; output: strict JSON
   `[{job_id, score, rationale, missing_skills}]`. On parse failure the batch
   falls back to per-job scoring; persistent failures record `last_error` and
   increment `attempts` (capped at 3, surfaced in the UI). The `scores.model`
   column records `backend:model` so scores from different backends are
   distinguishable.
3. **Digest** — selection is `notified_at IS NULL AND score ≥ threshold AND
   user_state = 'new' AND closed_at IS NULL` (never notify about a posting
   that has already closed — amendment during Task 1 review, 2026-07-09). Below-threshold jobs are left **unstamped** — so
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
  pattern): `enabled (default false), schedule ("0 1 * * *" — daily 1am,
  interpreted in cfg.timezone, already America/Los_Angeles on this install),
  score_threshold (70), scorer_backend ("agy"), scorer_model (Claude Opus 4.6
  via agy), max_scored_per_run (30),
  resume_path (default "~/.helix/workspace/jobs/resume.md")`.
  **Implementation note:** `agy --print --model` silently falls back to its
  default model on unrecognized ids (verified on this machine — Opus 4.6 is
  listed by `agy models` but the CLI-accepted id string is not documented).
  The matcher must pin the exact id during implementation and **fail loudly
  if the requested model cannot be confirmed**, never silently score with a
  fallback model.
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
  (`CronTrigger.from_crontab(schedule, timezone=cfg.timezone)` — the timezone
  argument is required in both validation and job registration), saves
  config, then immediately
  reschedules/adds/removes the fixed-id APScheduler job (same live-mutation
  pattern as the existing `/api/crons` routes) and returns the updated
  `next_run`. Threshold changes need no requeue mechanism — digest selection
  re-evaluates unstamped jobs every run (see Part 1).
- `GET/POST /api/jobs/companies`, `PATCH/DELETE
  /api/jobs/companies/{company_id}` — watchlist CRUD. The POST takes an
  adapter name from the registry plus an `adapter_config` validated against
  that adapter's typed config schema, and performs a **live test-fetch**
  through the adapter (`httpx.AsyncClient`, short timeout, no DB write
  unless validation succeeds) so a misconfigured company fails immediately
  instead of silently fetching nothing.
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
2. **Companies** — add form (name, adapter dropdown from the registry,
   adapter-specific config fields from its schema) with inline validation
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

- **Adapters**: recorded real fixtures per adapter (JSON for ATS adapters,
  HTML/embedded-data for custom ones) → assert normalized output,
  `external_id` stability across re-fetches, multi-location aggregation;
  malformed/empty payload cases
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

### Company onboarding runbook (`docs/superpowers/runbooks/onboard-company.md`)

A repeatable, agent-executable procedure. The runbook document is an
**implementation-phase deliverable** (it does not exist yet; this section is
its specification) and its acceptance test is being executed successfully
from a context-free agent session — first for the Google adapter during the
MVP build.

**Guardrails baked into the runbook:** never bypass access controls — if a
site requires auth, CAPTCHA, or signed/expiring endpoints, **stop and report
instead of working around it**; check the site's robots.txt and record which
paths the adapter touches; requests per run are bounded and declared in the
adapter (page count and any detail-fetch count); every adapter declares its
allowed remote hosts, and fetches outside them fail; `adapter_config` is
validated against a typed schema the adapter defines.

**Delegation policy:** the exploration-heavy steps (1–3: identifying the
source of truth, finding the data endpoint, capturing fixtures) are delegated
to the `agy` CLI on **Gemini 3.1 Pro** when possible (one-shot
`agy --print --sandbox` calls with the runbook step as the prompt); the
orchestrating agent verifies the returned endpoint/fixture before proceeding.
The same model-pinning caveat as the scorer applies (agy silently falls back
on unrecognized ids — `agy models` lists "Gemini 3.1 Pro (Low/High)"; pin the
accepted id during implementation). Steps 4–6 (adapter code, tests,
registration) stay with the orchestrating agent:

1. **Identify the source of truth.** Open the company's official careers
   page; inspect where the job data actually comes from (network requests or
   page URLs). If the board is hosted on Greenhouse / Lever / Ashby
   (`boards.greenhouse.io/{slug}`, `jobs.lever.co/{slug}`,
   `jobs.ashbyhq.com/{slug}`), no code is needed — go to step 5.
2. **Find the data source** behind a custom site (browser devtools / network
   inspection). Prefer, in order: a documented JSON API → an undocumented
   but stable JSON endpoint → server-rendered/embedded page data (like
   Google's `AF_initDataCallback` blobs). Not every site has JSON; embedded
   page data is acceptable. Record the URL shape, pagination rules (and any
   robots.txt restrictions on them), and required query params. If access
   requires auth/CAPTCHA/signed URLs — stop and report.
3. **Capture a fixture**: save one real response to
   `tests/fixtures/jobs/{adapter}.json` (trimmed to a few postings).
4. **Write the adapter** in `core/jobs/adapters/custom/{name}.py`
   implementing `BoardAdapter` (async `fetch(config) -> list[Job]`,
   plain-text descriptions, nullable fields, raw payload preserved), register
   it in the adapter registry, and add fixture-based tests mirroring the
   existing adapter tests.
5. **Register the company** via `POST /api/jobs/companies` (or the Companies
   panel) with the adapter name and `adapter_config`; the live test-fetch
   validates it end-to-end. Confirm jobs appear via `GET /api/jobs`.
6. **Verify ToS posture**: note in the adapter docstring what endpoints are
   used, that they serve public postings, which robots.txt paths were
   checked, the allowed hosts, and the bounded request count per run.

The Google Careers adapter is built during the MVP by following this runbook,
which doubles as its validation.

### Agent integration

A note in the workspace `TOOLS.md` documents the jobs DB path, API, and the
onboarding runbook path so the agent can answer conversational queries ("any
new matches this week?") and onboard new companies ("start watching Stripe")
from day one.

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

**Round 3 (gpt-5.6-sol, after company-first revisions)** — 10 findings.
Accepted: `FetchResult` with completeness flag gating the close rule;
per-run scoring cap; Google adapter policy (first-page-only filtered
queries — robots.txt disallows only `?page=` pagination, verified);
dedup contract (requisition-id-derived `external_id`, multi-location
aggregation); agy sandbox ≠ no-tools (enforceability check required, claude
fallback surfaced in status); model preflight via `agy models`; stale
ATS/slug wording replaced with registry-driven adapters; runbook guardrails
(stop rules, allowed hosts, typed configs, bounded requests); explicit
`timezone=cfg.timezone` in cron validation/registration; runbook marked as
implementation deliverable with context-free acceptance test. Adjusted:
demoting agy from default scorer — kept as default per user decision,
contingent on the no-tools check; "Claude Opus 4.6 (Thinking)" as a
documented CLI-accepted id — contradicted by local testing (silent fallback
observed), preflight requirement retained.
