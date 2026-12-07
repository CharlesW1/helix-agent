"""Google Careers adapter — first page of filtered queries ONLY.
Endpoints: https://www.google.com/about/careers/applications/jobs/results?q=...
Public postings; server-rendered HTML; stable numeric requisition ids in URLs.
robots.txt (checked 2026-07-09) disallows '?page=' results URLs — this adapter
never paginates and therefore always returns complete=False (jobs from this
source are never auto-closed). Requests per run = len(queries), bounded by
config validation to <= 5.
"""
import json
import re
from urllib.parse import quote

from core.jobs.models import FetchResult, Job
from core.jobs.adapters.base import checked_get, strip_html

_LINK_RE = re.compile(r'"jobs/results/(\d+)-([^"?]*)')
# Server-rendered results pages embed the full job records in an
# AF_initDataCallback blob (key ds:1): per row, [0]=requisition id,
# [1]=title, [3]=responsibilities HTML, [4]=qualifications HTML,
# [9]=locations [[display, [address], city, zip, state, country], ...],
# [10]=about-the-job HTML. Verified against live pages 2026-07-16.
_BLOB_RE = re.compile(r"AF_initDataCallback\(\{[^\[]{0,200}?key: 'ds:1'.*?data:(\[.*?\]), sideChannel", re.DOTALL)
_DESCRIPTION_FIELDS = (4, 10, 3)  # qualifications first — they matter most to the scorer
_MAX_DESCRIPTION_CHARS = 8000


def _row_meta(row) -> dict | None:
    """Map one blob job row to {title, location, description}; None if the
    row doesn't look like a job record."""
    try:
        locations = row[9] or []
        location = "; ".join(loc[0] for loc in locations if loc and loc[0]) or None
        parts = []
        for idx in _DESCRIPTION_FIELDS:
            field = row[idx]
            if isinstance(field, list) and len(field) > 1 and field[1]:
                parts.append(strip_html(field[1]))
        description = "\n\n".join(parts)[:_MAX_DESCRIPTION_CHARS] or None
        return {"title": row[1], "location": location, "description": description}
    except (IndexError, TypeError):
        return None


def _parse_embedded_jobs(html_text: str) -> dict:
    """Extract {requisition_id: {title, location, description}} from the ds:1
    blob. Returns {} if the blob is missing or unparseable (layout change)."""
    m = _BLOB_RE.search(html_text)
    if not m:
        return {}
    try:
        data = json.loads(m.group(1))
        rows = data[0] or []
    except (ValueError, IndexError, TypeError):
        return {}
    out = {}
    for row in rows:
        try:
            req_id = str(row[0])
        except (IndexError, TypeError):
            continue
        meta = _row_meta(row)
        if meta:
            out[req_id] = meta
    return out


def _extract_ds0(html_text: str):
    """Bracket-matched extraction of the detail page's ds:0 data array (it
    nests deeper than the lazy ds:1 regex tolerates). None if absent/broken."""
    anchor = html_text.find("key: 'ds:0'")
    if anchor < 0:
        return None
    start = html_text.find("[", html_text.find("data:", anchor))
    if start < 0:
        return None
    depth, k, in_str, esc = 0, start, False, False
    limit = min(len(html_text), start + 2_000_000)
    while k < limit:
        ch = html_text[k]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(html_text[start:k + 1])
                    except ValueError:
                        return None
        k += 1
    return None


def _is_error_details(data) -> bool:
    """True when ds:0 is the explicit 'posting no longer exists' record:
    [5, None, [['type.googleapis.com/corp.hiring.cportal.api.v1.ErrorDetails', ...]]]."""
    try:
        return any(
            isinstance(item, list) and "cportal.api.v1.ErrorDetails" in str(item[0])
            for item in (data[2] or [])
        )
    except (IndexError, TypeError):
        return False


_NOT_FOUND_RE = re.compile(r">\s*Job not found\.?\s*<", re.IGNORECASE)


def _is_not_found_page(html_text: str, req_id: str, data) -> bool:
    """True for the current removed-posting page (verified live 2026-12-04):
    ds:0 decodes to an empty array, the page renders a "Job not found."
    heading, and the requested requisition id is echoed in the page. All
    three must hold, so a layout change or a different job never closes."""
    return (data == [] and bool(_NOT_FOUND_RE.search(html_text))
            and str(req_id) in html_text)


class GoogleCareersAdapter:
    name = "google"
    allowed_hosts = ["www.google.com"]
    # First-page-only listings never prove a job is gone, so the service
    # re-checks unlisted open jobs through fetch_details.
    needs_liveness_checks = True

    def config_schema(self, cfg: dict) -> dict:
        queries = (cfg or {}).get("queries") or []
        # A bare string would iterate into single-character queries.
        if not isinstance(queries, list) or not queries or not all(isinstance(q, str) and q.strip() for q in queries):
            raise ValueError("google adapter requires config {'queries': [<search terms>]}")
        if len(queries) > 5:
            raise ValueError("google adapter allows at most 5 queries per company")
        out = {"queries": [q.strip() for q in queries]}
        if cfg.get("location"):
            out["location"] = str(cfg["location"]).strip()
        return out

    async def fetch(self, cfg: dict, client) -> FetchResult:
        cfg = self.config_schema(cfg)
        by_id: dict[str, Job] = {}
        warnings = []
        last_error = None
        failed_queries = 0
        for q in cfg["queries"]:
            url = f"https://www.google.com/about/careers/applications/jobs/results?q={quote(q)}"
            if cfg.get("location"):
                url += f"&location={quote(cfg['location'])}"
            try:
                html_text = (await checked_get(client, url, self.allowed_hosts)).text
            except Exception as exc:
                # Results are never complete, so a partial set closes nothing;
                # keep the other queries' jobs.
                last_error = exc
                failed_queries += 1
                warnings.append(f"query {q!r}: fetch failed — {exc}")
                continue
            matches = _LINK_RE.findall(html_text)
            if not matches:
                warnings.append(f"query {q!r}: no job links found — page layout may have changed")
                continue
            embedded = _parse_embedded_jobs(html_text)
            if not embedded:
                warnings.append(
                    f"query {q!r}: embedded job data (ds:1 blob) not found — "
                    "locations/descriptions unavailable, page layout may have changed"
                )
            for req_id, slug in matches:
                meta = embedded.get(req_id, {})
                previous = by_id.get(req_id)
                if previous is not None:
                    # Keep the richer record: a later query's page may carry
                    # blob data that an earlier (blobless) page lacked.
                    if not (meta.get("description")
                            and previous.description.startswith("(Google Careers listing:")):
                        continue
                title = meta.get("title") or slug.replace("-", " ").strip().title()
                description = meta.get("description") or (
                    # Bounded so a long title can't push the placeholder past
                    # the service's enrichment threshold (200 chars).
                    f"(Google Careers listing: {title[:80]} — open URL for full description)"
                )
                by_id[req_id] = Job(
                    company_id=0,
                    external_id=req_id,
                    title=title,
                    url=f"https://www.google.com/about/careers/applications/jobs/results/{req_id}-{slug}",
                    description=description,
                    location=meta.get("location") or cfg.get("location"),
                    department=None, posted_at=None,
                    raw_json=json.dumps({"query": q, "id": req_id, "slug": slug}),
                )
        if failed_queries == len(cfg["queries"]):
            raise last_error
        return FetchResult(jobs=list(by_id.values()), complete=False, warnings=warnings,
                           partial_failure=failed_queries > 0)

    async def fetch_details(self, job, client) -> dict | None:
        """Fetch the job detail page. Returns {'title','location','description'}
        for a live posting; {'closed': True} ONLY when ds:0 decodes to the
        explicit ErrorDetails record (posting removed — verified live
        2026-07-16); a text-only {'description': ...} fallback when ds:0 is
        missing/unparseable or its id doesn't match (never closure on
        ambiguity). Network errors propagate — the service records warnings."""
        resp = await checked_get(client, job.url, self.allowed_hosts)
        text = resp.text
        data = _extract_ds0(text)
        if data is not None:
            row = data[0] if data and isinstance(data[0], list) else None
            if row and str(row[0]) == str(job.external_id):
                meta = _row_meta(row)
                if meta:
                    return meta
            elif _is_error_details(data) or _is_not_found_page(text, job.external_id, data):
                return {"closed": True}
        # Fallback: plain body text sliced at the role content heading, which
        # drops nav/boilerplate that would eat the scorer's character budget.
        body_match = re.search(r"<body.*?>(.*?)</body>", text, re.DOTALL | re.IGNORECASE)
        plain = strip_html(body_match.group(1) if body_match else text)
        anchor = plain.find("Minimum qualifications")
        if anchor > 0:
            plain = plain[anchor:]
        plain = plain[:_MAX_DESCRIPTION_CHARS]
        return {"description": plain} if plain else None
