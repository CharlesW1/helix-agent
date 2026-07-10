# Company Onboarding Runbook

## Prerequisites
- The job monitor backend is running.
- Access to the `agy` CLI for exploration tasks.

## Phase 1: Investigate

**Delegation policy:** exploration steps 1–3 run via `agy` on Gemini 3.1 Pro when possible (`agy -p --sandbox <step prompt>`), orchestrator verifies endpoint/fixture before writing code.

1. **Identify the source of truth.**
   Open the company's official careers page. Inspect where the job data actually comes from (network requests or page URLs). If the board is hosted on Greenhouse (`boards.greenhouse.io/{slug}`), Lever (`jobs.lever.co/{slug}`), or Ashby (`jobs.ashbyhq.com/{slug}`), no custom code is needed — skip to step 5.

2. **Find the data source** behind a custom site.
   Use browser devtools / network inspection.
   **Source preference order:** documented JSON API → stable undocumented JSON → server-rendered/embedded page data.
   Not every site has JSON; embedded page data is acceptable. Record the URL shape, pagination rules, and required query params.

3. **Capture a fixture.**
   Save one real captured response, trimmed, at `tests/fixtures/jobs/<adapter>.json|.html`.

## Phase 2: Implement

4. **Write the adapter.**
   Implement `BoardAdapter` in `core/jobs/adapters/custom/<name>.py`.
   - Every adapter declares `allowed_hosts`, bounded requests per run, and a typed `config_schema`; check robots.txt for every path the adapter touches and record findings in the adapter docstring.
   - Write fixture-based tests mirroring the existing adapter tests.
   - **Fixture requirements:** tests assert normalized output, `external_id` stability, and (where applicable) multi-location aggregation.

## Phase 3: Register & verify

5. **Register the company.**
   Registration: implement `BoardAdapter`, add to `ADAPTERS` in `core/jobs/adapters/__init__.py`, then `POST /api/jobs/companies` (or the Companies panel) and confirm via the live test-fetch + `GET /api/jobs`.

6. **Verify ToS posture.**
   Note in the adapter docstring what endpoints are used, that they serve public postings, which robots.txt paths were checked, the allowed hosts, and the bounded request count per run.

## Stop rules
- auth walls, CAPTCHA, signed/expiring URLs → stop and report; never bypass access controls.

## Example: how the Google adapter was onboarded
The Google Careers adapter was onboarded by observing the following:
- **robots.txt check:** The site's robots.txt disallows `?page=` results URLs. 
- **first-page policy:** Because of the robots.txt restriction, the adapter never paginates and only fetches the first page of a small set of filtered queries, always returning `complete=False`.
- **numeric requisition ids:** The server-rendered HTML contains job links shaped like `jobs/results/<numeric-id>-<slug>?...`, where the numeric prefix is the stable requisition id used as the `external_id`.
