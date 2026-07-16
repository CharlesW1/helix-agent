# Company Onboarding Runbook

## Prerequisites
- Source preference order: documented JSON API → stable undocumented JSON → server-rendered/embedded page data.

## Phase 1 Investigate
Delegation policy: exploration steps 1–3 run via `agy` on Gemini 3.1 Pro when possible (`agy -p --sandbox <step prompt>`), orchestrator verifies endpoint/fixture before writing code.

1. **Identify the source of truth.**
   Open the company's official careers page; inspect where the job data actually comes from (network requests or page URLs). If the board is hosted on Greenhouse / Lever / Ashby (`boards.greenhouse.io/{slug}`, `jobs.lever.co/{slug}`, `jobs.ashbyhq.com/{slug}`), no code is needed — go to step 5.

2. **Find the data source** behind a custom site.
   Use browser devtools / network inspection.
   Source preference order: documented JSON API → stable undocumented JSON → server-rendered/embedded page data.
   Record the URL shape, pagination rules (and any robots.txt restrictions on them), and required query params.

3. **Capture a fixture.**
   Fixture: one real captured response, trimmed, at `tests/fixtures/jobs/<adapter>.json|.html`; tests assert normalized output, `external_id` stability, and (where applicable) multi-location aggregation.

## Phase 2 Implement

4. **Write the adapter.**
   Write the adapter in `core/jobs/adapters/custom/{name}.py` implementing `BoardAdapter`.
   Every adapter declares `allowed_hosts`, bounded requests per run, and a typed `config_schema`; check robots.txt for every path the adapter touches and record findings in the adapter docstring.

## Phase 3 Register & verify

5. **Register the company.**
   Registration: implement `BoardAdapter`, add to `ADAPTERS` in `core/jobs/adapters/__init__.py`, then `POST /api/jobs/companies` (or the Companies panel) and confirm via the live test-fetch + `GET /api/jobs`.

6. **Verify ToS posture.**
   Note in the adapter docstring what endpoints are used, that they serve public postings, which robots.txt paths were checked, the allowed hosts, and the bounded request count per run.

## Stop rules
- Stop rules: auth walls, CAPTCHA, signed/expiring URLs → stop and report; never bypass access controls.

## Example: how the Google adapter was onboarded
- **robots.txt check:** The robots.txt at google.com disallows `?page=` results URLs.
- **first-page policy:** Because of the robots.txt restrictions, the adapter only fetches the first page of results.
- **numeric requisition ids:** Stable numeric requisition ids are embedded in the job page URLs and used as the `external_id`.
