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
            locations = row[9] or []
            location = "; ".join(loc[0] for loc in locations if loc and loc[0]) or None
            parts = []
            for idx in _DESCRIPTION_FIELDS:
                field = row[idx]
                if isinstance(field, list) and len(field) > 1 and field[1]:
                    parts.append(strip_html(field[1]))
            description = "\n\n".join(parts)[:_MAX_DESCRIPTION_CHARS] or None
            out[req_id] = {"title": row[1], "location": location, "description": description}
        except (IndexError, TypeError):
            continue
    return out


class GoogleCareersAdapter:
    name = "google"
    allowed_hosts = ["www.google.com"]

    def config_schema(self, cfg: dict) -> dict:
        queries = (cfg or {}).get("queries") or []
        if not queries or not all(isinstance(q, str) and q.strip() for q in queries):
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
        for q in cfg["queries"]:
            url = f"https://www.google.com/about/careers/applications/jobs/results?q={quote(q)}"
            if cfg.get("location"):
                url += f"&location={quote(cfg['location'])}"
            html_text = (await checked_get(client, url, self.allowed_hosts)).text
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
        return FetchResult(jobs=list(by_id.values()), complete=False, warnings=warnings)

    async def fetch_description(self, job, client) -> str | None:
        """Fetch the job detail page and return its plain text. Network/parse
        errors propagate — the service records them as per-job warnings."""
        from core.jobs.adapters.base import strip_html
        resp = await checked_get(client, job.url, self.allowed_hosts)
        text = resp.text
        body_match = re.search(r"<body.*?>(.*?)</body>", text, re.DOTALL | re.IGNORECASE)
        plain = strip_html(body_match.group(1) if body_match else text)
        # Detail pages open the role content with this heading; slicing there
        # drops nav/boilerplate that would eat the scorer's character budget.
        anchor = plain.find("Minimum qualifications")
        if anchor > 0:
            plain = plain[anchor:]
        return plain[:8000] or None
